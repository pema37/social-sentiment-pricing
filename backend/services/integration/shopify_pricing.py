"""
Shopify Pricing Mixin - Price updates with post-push verification.

Methods:
  - update_price: Push new price to Shopify variant via GraphQL mutation
  - _verify_price_update: Re-fetch product to confirm price was applied

Uses from ShopifyService (via self):
  - _graphql(), _get_shop_domain(), _gid(), _auth_headers()
  - fetch_single_product() (from ShopifyProductsMixin)
  - retry_config, PRICE_VERIFICATION_TOLERANCE

FIXED (2026-02-22): Replaced deprecated `productVariantUpdate` mutation with
`productVariantsBulkUpdate`. Shopify removed `productVariantUpdate` after
sunsetting API version 2025-10. The new mutation requires `productId` as a
top-level argument alongside a `variants` array.
See: https://shopify.dev/docs/api/admin-graphql/latest/mutations/productVariantsBulkUpdate

FIXED (2026-03-29): AP-003 — Three verification bugs resolved:

BUG 1 — Verification direction: diff = actual - expected then checked >= 0
  only passed when actual >= expected. Any float representation where
  actual < expected by even $0.001 caused false failure. Fixed: use abs(diff)
  with symmetric tolerance on both sides.

BUG 2 — No delay before re-fetch: Shopify GraphQL has propagation delay.
  Re-fetching immediately returned the old price, causing false verification
  failure even on successful mutations. Fixed: asyncio.sleep(1.5) before
  re-fetch (minimal delay, avoids most propagation lag without slowing the
  approval flow significantly).

BUG 3 — Scope errors buried in generic FAILED: userErrors containing a
  permissions error (write_products scope missing) returned PriceUpdateResult.FAILED
  with no signal for the caller to surface a reconnect/re-auth CTA.
  Fixed: scan userErrors for "ACCESS_DENIED" / "unauthorized" and return
  PriceUpdateResult.UNAUTHORIZED so approval_service can surface the right error.

FIXED (2026-12-11): BUG-323 — the same missing scope reported as a top-level
  GraphQL error ("Access denied for ... field", raised by _graphql() as a
  ValueError) is UNAUTHORIZED too, no longer a plain FAILED push.

FIXED (2026-12-16): push-a —
  * A mutation Shopify throttled (its rate limit: a THROTTLED GraphQL error with HTTP 200,
    which _graphql() raises as ShopifyThrottledError, a ValueError) fell into the ValueError
    branch and was a FAILED push ("GraphQL error: Throttled"). Shopify checks its cost bucket
    before it runs a request, so the mutation changed nothing and may be sent again: it is
    RATE_LIMITED now, with a fixed text, and is not sent again here.
  * _verify_price_update logged a failed check with logger.exception, in a frame whose
    arguments hold the decrypted access token: an error tracker that sends the frames' local
    variables could carry the token off (BUG-497). It logs a warning with the exception's
    type only: no exc_info, no exception text. The module's other logs carry neither.
  * PriceUpdateResponse.error carried an exception's text for a store that could not be
    reached (str(e)) and for a failed check ("Verification error: <text>"). Fixed texts
    now; Shopify's own messages (userErrors, top-level GraphQL errors) are still passed on.
  * A userError whose code is null (the field is nullable) raised AttributeError out of
    update_price; it is read as no code.

FIXED (2026-12-24): BUG-911 — a product that could not be read was taken for one that is gone.
  * Before the update, for a link without a variant id: the answer says what failed (the rate
    limit, the credentials, no connection), as for the mutation. It was PRODUCT_NOT_FOUND.
  * After it: when the check cannot read the store, or the variant is not among those it reads
    (the first variant's price was compared then), the mutation's own answer, which holds the
    variant's price, decides. It was FAILED, and the apply put the old price back.
  * old_price is the price of the variant that is updated, not of the product's first one.
"""

import asyncio
import logging
import re
from decimal import Decimal, InvalidOperation

import httpx

from .circuit_breaker import CircuitOpenError
from .exceptions import ProductFetchError
from .http_client import RetryableClient
from .schemas import (
    PriceUpdateRequest,
    PriceUpdateResponse,
    PriceUpdateResult,
)
from .shopify_orders import documented_error_codes

logger = logging.getLogger(__name__)

# Seconds to wait before re-fetching after a mutation.
# Shopify GraphQL has propagation delay — immediate re-fetch can return stale data.
_VERIFICATION_DELAY_SECONDS = 1.5

# PriceUpdateResponse.error for these failures (push-a, 2026-12-16): fixed texts, never an
# exception's own. The callers put the error in their push results and log it, or `logged_as`
# where a response has one: Shopify's messages are in `error` then, and in no log line (BUG-711).
_THROTTLED_TEXT = "Shopify refused the update for its rate limit; nothing was changed. Try again later."
_UNREACHABLE_TEXT = "Could not reach the store"
# _verify_price_update's error when the check itself failed (the response says "Price
# verification failed: " before it).
_CHECK_FAILED_TEXT = "Could not read the store's price after the update"

# A name of Shopify's schema, as a userError's code is one.
_ERROR_CODE = re.compile(r"[A-Z][A-Z0-9_]{0,99}")


def _user_error_codes(user_errors: list[dict]) -> str:
    """The codes of a mutation's userErrors for the log, each once: not their messages, nor a code that is no name."""
    codes = [e.get("code") or "" for e in user_errors]
    return ", ".join(dict.fromkeys(code if _ERROR_CODE.fullmatch(code) else "no code" for code in codes))


def _variant_price(product, variant_id: str) -> float | None:
    """The price of that variant of a fetched product; None when it is not known."""
    variants = product.variants if product else None
    return next((v.price for v in variants or [] if str(v.id) == str(variant_id)), None)


class ShopifyPricingMixin:
    """Price update and verification for ShopifyService."""

    async def update_price(
        self,
        store_url: str,
        access_token: str,
        request: PriceUpdateRequest,
    ) -> PriceUpdateResponse:
        # Imported here: shopify_service imports this module.
        from .shopify_service import ShopifyGraphQLError, ShopifyThrottledError

        shop_domain = self._get_shop_domain(store_url)

        try:
            # Resolve variant ID and capture old price in a single fetch.
            variant_id = request.external_variant_id
            if not variant_id:
                try:
                    product = await self.fetch_single_product(
                        store_url, access_token, request.external_product_id, raise_on_failure=True
                    )
                except ProductFetchError as e:
                    # Nothing was sent: answered below with what failed, as for the mutation.
                    raise (e.__cause__ or e) from None
                if product and product.variants:
                    variant_id = product.variants[0].id
                    old_price = product.variants[0].price
                else:
                    return PriceUpdateResponse(
                        result=PriceUpdateResult.PRODUCT_NOT_FOUND,
                        external_product_id=request.external_product_id,
                        error="No variant found",
                    )
            else:
                current = await self.fetch_single_product(store_url, access_token, request.external_product_id)
                old_price = _variant_price(current, variant_id)

            mutation = """
                mutation ProductVariantsBulkUpdate(
                    $productId: ID!,
                    $variants: [ProductVariantsBulkInput!]!
                ) {
                    productVariantsBulkUpdate(
                        productId: $productId,
                        variants: $variants
                    ) {
                        productVariants {
                            id
                            price
                        }
                        userErrors {
                            field
                            message
                            code
                        }
                    }
                }
            """

            variant_input = {
                "id": self._gid("ProductVariant", variant_id),
                "price": str(request.new_price),
            }
            if request.compare_at_price:
                variant_input["compareAtPrice"] = str(request.compare_at_price)

            variables = {
                "productId": self._gid("Product", request.external_product_id),
                "variants": [variant_input],
            }

            async with RetryableClient(store_url, "shopify", self.retry_config, 10.0) as rc:
                data = await self._graphql(rc, shop_domain, access_token, mutation, variables)

            mutation_result = data.get("productVariantsBulkUpdate") or {}
            user_errors = mutation_result.get("userErrors", [])

            if user_errors:
                # AP-003 BUG 3: Detect scope/permission errors specifically.
                # "code": "ACCESS_DENIED" or message containing "unauthorized"
                # means write_products scope is missing — surface UNAUTHORIZED
                # so the caller can show a reconnect CTA, not a generic error.
                # A userError's code is nullable in Shopify's schema (null was read as text and
                # raised AttributeError until 2026-12-16): no code, or no message, reads as "".
                is_auth_error = any(
                    (e.get("code") or "").upper() in ("ACCESS_DENIED", "UNAUTHORIZED")
                    or "unauthorized" in (e.get("message") or "").lower()
                    or "access" in (e.get("message") or "").lower()
                    for e in user_errors
                )
                msg = "; ".join(e.get("message") or "" for e in user_errors)
                logged_as = f"Shopify rejected update ({_user_error_codes(user_errors)})"

                if is_auth_error:
                    logger.warning(
                        f"Shopify price update rejected — scope/permission error "
                        f"for product {request.external_product_id}: {logged_as}. "
                        "Merchant may need to reconnect to grant write_products scope."
                    )
                    return PriceUpdateResponse(
                        result=PriceUpdateResult.UNAUTHORIZED,
                        external_product_id=request.external_product_id,
                        error=f"Missing write_products scope — reconnect required: {msg}",
                        logged_as=logged_as,
                    )

                return PriceUpdateResponse(
                    result=PriceUpdateResult.FAILED,
                    external_product_id=request.external_product_id,
                    error=f"Shopify rejected update: {msg}",
                    logged_as=logged_as,
                )

            # AP-003 BUG 2: Wait for Shopify propagation before re-fetching.
            await asyncio.sleep(_VERIFICATION_DELAY_SECONDS)

            verification = await self._verify_price_update(
                store_url=store_url,
                access_token=access_token,
                external_product_id=request.external_product_id,
                variant_id=variant_id,
                expected_price=request.new_price,
            )
            if verification["error"] == _CHECK_FAILED_TEXT and self._took_the_price(
                mutation_result, variant_id, request.new_price
            ):
                verification = {"success": True}

            if not verification["success"]:
                logger.error(
                    f"Price verification failed for product {request.external_product_id}: "
                    f"expected ${request.new_price}, got ${verification.get('actual_price')}. "
                    f"Reason: {verification.get('error')}"
                )
                return PriceUpdateResponse(
                    result=PriceUpdateResult.FAILED,
                    external_product_id=request.external_product_id,
                    old_price=old_price,
                    new_price=request.new_price,
                    error=f"Price verification failed: {verification.get('error')}",
                )

            logger.info(
                f"Price update confirmed for product {request.external_product_id}: ${old_price} -> ${request.new_price}"
            )
            return PriceUpdateResponse(
                result=PriceUpdateResult.SUCCESS,
                external_product_id=request.external_product_id,
                old_price=old_price,
                new_price=request.new_price,
            )

        except CircuitOpenError:
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error="Service temporarily unavailable",
            )
        except httpx.HTTPStatusError as e:
            result_map = {
                # No 404: the GraphQL address answers it for the shop, never for a product (BUG-911).
                401: PriceUpdateResult.UNAUTHORIZED,
                429: PriceUpdateResult.RATE_LIMITED,
            }
            return PriceUpdateResponse(
                result=result_map.get(e.response.status_code, PriceUpdateResult.FAILED),
                external_product_id=request.external_product_id,
                error=f"HTTP {e.response.status_code}",
            )
        except httpx.RequestError as e:
            # The class only: an httpx error's text can quote the remote side (push-a: it
            # was the response's error, str(e)).
            logger.warning(
                f"Shopify price update for product {request.external_product_id} failed: "
                f"the store could not be reached ({type(e).__name__})"
            )
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error=_UNREACHABLE_TEXT,
            )
        except ShopifyThrottledError as e:
            # Before `except ValueError`, which it is too. Shopify's rate limit (BUG-472): it
            # checks the cost bucket before it runs a request, so the mutation changed nothing
            # and may be sent again once the bucket has refilled; _graphql() has already
            # marked the store as rate limited for e.retry_after seconds. RATE_LIMITED, a
            # retryable failure (push-a, 2026-12-16: it was a FAILED push).
            logger.warning(
                f"Shopify price update for product {request.external_product_id} refused for its rate limit "
                f"(THROTTLED): nothing was changed; the store can take requests again in {e.retry_after}s"
            )
            return PriceUpdateResponse(
                result=PriceUpdateResult.RATE_LIMITED,
                external_product_id=request.external_product_id,
                error=_THROTTLED_TEXT,
            )
        except ValueError as e:
            # BUG-323: a missing access scope comes back as a top-level GraphQL error
            # (HTTP 200, "Access denied for productVariantsBulkUpdate field. Required
            # access: `write_products` access scope."), which _graphql() raises as
            # ValueError("GraphQL error: ..."). Until 2026-12-11 it was reported as a
            # plain FAILED push, so the merchant was never asked to reconnect.
            message = str(e)
            logged_as = type(e).__name__
            if isinstance(e, ShopifyGraphQLError):
                logged_as += f" ({documented_error_codes(e)})"
            if "access denied" in message.lower():
                logger.warning(
                    f"Shopify price update refused — access denied for product "
                    f"{request.external_product_id}: {logged_as}. "
                    "Merchant may need to reconnect to grant write_products scope."
                )
                return PriceUpdateResponse(
                    result=PriceUpdateResult.UNAUTHORIZED,
                    external_product_id=request.external_product_id,
                    error=f"Missing write_products scope — reconnect required: {message}",
                    logged_as=logged_as,
                )
            return PriceUpdateResponse(
                result=PriceUpdateResult.FAILED,
                external_product_id=request.external_product_id,
                error=message,
                logged_as=logged_as,
            )

    def _took_the_price(self, mutation_result: dict, variant_id: str, expected_price: Decimal) -> bool:
        """Whether the mutation's own answer gives the variant the expected price."""
        gid = self._gid("ProductVariant", variant_id)
        for variant in mutation_result.get("productVariants") or []:
            if variant.get("id") == gid:
                try:
                    diff = abs(Decimal(str(variant.get("price"))) - Decimal(str(expected_price)))
                except InvalidOperation:
                    return False
                return diff <= self.PRICE_VERIFICATION_TOLERANCE
        return False

    async def _verify_price_update(
        self,
        store_url: str,
        access_token: str,
        external_product_id: str,
        variant_id: str,
        expected_price: Decimal,
    ) -> dict:
        """
        Verify that a price update was actually applied in Shopify.

        AP-003 BUG 1 FIX: Use abs(diff) with symmetric tolerance.
        The original check (0 <= diff <= tolerance) only passed when
        actual >= expected, causing false failures when Shopify returned
        a float like 19.989999 for an expected 19.99.
        """
        try:
            updated_product = await self.fetch_single_product(
                store_url, access_token, external_product_id, raise_on_failure=True
            )
            if not updated_product:
                return {"success": False, "actual_price": None, "error": "Could not fetch product after update"}

            actual_price = _variant_price(updated_product, variant_id)
            if actual_price is None:
                # The product has no such variant (any more). Another variant's price says nothing of this one.
                return {"success": False, "actual_price": None, "error": _CHECK_FAILED_TEXT}

            actual_decimal = Decimal(str(actual_price))
            expected_decimal = Decimal(str(expected_price))

            # FIX: symmetric abs() tolerance — passes for both upward and
            # downward float representation differences within $0.02.
            diff = abs(actual_decimal - expected_decimal)
            if diff <= self.PRICE_VERIFICATION_TOLERANCE:
                return {"success": True, "actual_price": actual_decimal, "error": None}

            return {
                "success": False,
                "actual_price": actual_decimal,
                "error": f"Expected ${expected_decimal}, but Shopify shows ${actual_decimal} (diff ${diff})",
            }
        except Exception as e:
            # A warning with the exception's type only (push-a, BUG-497): no exc_info, which
            # lets an error tracker send this frame's variables (access_token, decrypted), and
            # no exception text, which can quote the store's answer. Neither is in the result.
            logger.warning(
                f"Could not verify the price update for product {external_product_id}: "
                f"the check failed ({e if isinstance(e, ProductFetchError) else type(e).__name__})"
            )
            return {"success": False, "actual_price": None, "error": _CHECK_FAILED_TEXT}
