# backend/services/integration/product_sync_service.py
"""
Product Sync Service - Bi-directional product synchronization.

MIGRATED (2026-02-15): _push_to_shopify REST → GraphQL Admin API

Handles:
1. Creating SSP products in WooCommerce (push)
2. Creating WooCommerce products in SSP (pull) - existing
3. Auto-creating ProductIntegrationLink after sync

This ensures every product has a proper link for price updates.

PATCHED (2026-02-21):
- _get_existing_link: Added external_variant_id param for variant-level lookups
- _create_integration_link: Fixed Decimal→float type mismatch, removed nonexistent field
- link_existing_product: Variant-aware — won't overwrite wrong variant's link

FIXED (2026-12-10, BUG-461): only an enabled link links a product to a store. A full
sync disables the link of a product it did not see (LinkRepository.disable_missing), and
a products/delete webhook does too; bulk_push_products counted such a product as linked
(its query took every link, in any state and to any store), so it was never pushed or
relinked, and push_product_to_store answered "Product already linked" for it. A product
whose links to a store are all disabled is now checked against the store before anything
is created (_push_over_stale_links): a second productCreate for a product the store still
has would put a duplicate in the merchant's store. bulk_push_products also takes the
integration_id the route always received and ignored. Pushes of one product to one store
run one at a time (a Postgres advisory lock, see push_product_to_store): two at once (two
tabs, a bulk run and a single sync) both read the same link, and both created the product
in the store.

FIXED (2026-12-11, BUG-469): Shopify answers this app's requests for API version 2025-10
(ShopifyService.API_VERSION) from 2026-01, the oldest version it still supports. There,
productCreate's `input: ProductInput` is deprecated and ProductInput has neither `variants`
nor `bodyHtml`, so the mutation _push_to_shopify sent was refused for every product. It now
creates the product with productCreate(product: ProductCreateInput) and sets the price and
SKU of the product's default variant with productVariantsBulkUpdate; a product whose variant
update fails is deleted again, and one Shopify does not delete either is still linked
(error_code PRODUCT_INCOMPLETE). The service no longer keeps a copy of the API version
(SHOPIFY_API_VERSION): its Shopify requests go through ShopifyService._graphql(). A relink
(BUG-461) now also takes the prices the store just gave for the product.

FIXED (2026-12-11, BUG-470 and BUG-472 follow-up): productCreate is not sent again after a
failure that may have come after Shopify created the product, and now every such failure
says so, not only a timeout: an HTTP 5xx, a connection that broke after the request went
out, top-level GraphQL errors, an answer that cannot be read. A request Shopify throttled
(ShopifyThrottledError) ran no part of it: it is sent once more after the wait the store's
cost bucket needs, instead of ending the push ("Could not push the product to Shopify") or
deleting a product just created ("Shopify could not be reached").

FIXED (2026-12-14, BUG-470 follow-up): top-level GraphQL errors whose codes all say that
Shopify refused the productCreate before running it (ACCESS_DENIED, SHOP_INACTIVE,
MAX_COST_EXCEEDED; ShopifyGraphQLError.codes) no longer tell the merchant that the product
may have been created; INTERNAL_SERVER_ERROR, an unknown code and an error without a code
still do. A productDelete that does not confirm the delete is followed by product(id:): the
delete is retried, and the retry of a delete that went through but whose answer was lost
answers "Product does not exist", which made the push return the ids of a deleted product
(PRODUCT_INCOMPLETE) for its caller to link. A null product now counts as deleted. The
create no longer sends vendor "": ProductCreateInput.vendor is optional, and a product has
no vendor.

FIXED (2026-12-29, BUG-667): Shopify takes a second product with the SKU of another, which
WooCommerce refuses. A product that nothing links to its item in the store (one unlinked, or
imported from a file) was created there again. Shopify is now asked for the SKU first.

FIXED (2026-12-31, BUG-841 and BUG-842): a store item is linked once. A push whose webhook had
linked the new item before it takes that link over. WooCommerce is asked for the item that a sync
has made a product's SKU of: the item has none itself, so WooCommerce did not refuse a second one.
"""

import hashlib
import json
import logging
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.encryption import decrypt_token
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    ProductIntegrationLink,
)
from models.product import Product
from services.integration.exceptions import CredentialsInvalidError, ItemNotLinkedError
from services.integration.schemas import ExternalProduct, ExternalProductVariant
from services.integration.shopify_auth import InvalidShopDomainError
from services.integration.store_turns import store_turn
from services.integration.stored_credentials import credential_reader, record_reconnect_required
from services.integration.token_manager import TokenRefreshUnavailableError, get_access_token

if TYPE_CHECKING:
    from services.integration.base import EcommerceService
    from services.integration.http_client import RetryableClient
    from services.integration.shopify_service import ShopifyService

logger = logging.getLogger(__name__)

# The error of a push to a store whose saved credentials cannot be read (BUG-012): the pages
# show it as it is. Its error_code is CredentialsInvalidError.DEFAULT_MESSAGE.
CREDENTIALS_UNREADABLE = "The store's saved credentials could not be read. Reconnect the store."

# The error of a push while Shopify cannot renew an expired access token (BUG-1127). That may pass:
# the credentials are kept, and no reconnect is asked for.
ACCESS_NOT_RENEWED = (
    "The store's access could not be renewed just now. Nothing was created: try again in a few minutes."
)

# Why an item is not linked by hand (look_up_store_item).
NO_SUCH_STORE_PRODUCT = "The store has no product with this ID"
NO_SUCH_STORE_VARIANT = "This product of the store has no variant with this ID"
STORE_NOT_ASKED = (
    "The store could not be asked for this product just now. Nothing was linked: try again in a few minutes."
)
STORE_NOT_CONNECTED = "Integration is not active. Reconnect the store, then try again."
# Both platforms number their products and variants. As a sync writes the number, so no zero in front.
_STORE_ID = re.compile(r"[1-9][0-9]{0,17}")

# What a store says about a product a disabled link points to (_store_product_state).
STORE_HAS_PRODUCT = "present"
STORE_LACKS_PRODUCT = "gone"
STORE_ANSWER_UNCLEAR = "unknown"

# WooCommerce's answer for a product id it does not have: HTTP 404 with this code
# (WC_REST_CRUD_Controller::get_item, "woocommerce_rest_{post_type}_invalid_id").
WOOCOMMERCE_NO_SUCH_PRODUCT = "woocommerce_rest_product_invalid_id"

# error_code of a Shopify push that created the product, could not set its price and SKU,
# and deleted it again: nothing is left in the store, and the push can be tried again.
SHOPIFY_PRODUCT_REMOVED = "VARIANT_UPDATE_FAILED"
# ... that could not delete it either. The result then carries the store product's ids
# (external_product_id, external_variant_id), and the caller links them all the same: the
# product left in the store is linked, not an orphan, and the next push does not create
# another one (_names_a_store_product).
SHOPIFY_PRODUCT_INCOMPLETE = "PRODUCT_INCOMPLETE"
# error_code of a Shopify push whose productCreate Shopify refused for its rate limit:
# throttled twice (_shopify_graphql sends a throttled request once more), or HTTP 429.
# Shopify checks its limits before it runs a request: nothing was created.
SHOPIFY_RATE_LIMITED = "RATE_LIMITED"
# error_code of a Shopify push whose productCreate may have created the product without the
# push getting its id (_shopify_create_may_have_run): an HTTP 5xx, a connection that broke,
# an answer that is not JSON. Its error says to check the store before pushing again
# (SHOPIFY_PRODUCT_MAY_EXIST), as do those of a timeout (TIMEOUT) and of top-level GraphQL
# errors (API_ERROR) in the same position.
SHOPIFY_CREATE_OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
SHOPIFY_PRODUCT_MAY_EXIST = "The product may have been created anyway: check the store before you push it again."
# How many pages of a hundred variants the search for a SKU reads (_shopify_item_with_sku).
SHOPIFY_SKU_SEARCH_PAGES = 10
# The SKU a sync gives an item without one: its variant's id, or its product's in older ones
# (ProductSyncHandler._generate_sku). The store's item still has none.
_SKU_FROM_SHOPIFY_ID = re.compile(r"SHOPIFY-([0-9]+)")
_SKU_FROM_WOOCOMMERCE_ID = re.compile(r"WOOCOMMERCE-([0-9]+)")
# What a request Shopify throttled is reported as.
SHOPIFY_THROTTLED = "Shopify is rate limiting this app's requests to the store"
# The extensions.code values of top-level GraphQL errors by which Shopify refuses a request
# as a whole, before running any of it (BUG-470 follow-up). Shopify's reference
# (admin-graphql/2026-01, "Status and error codes"): THROTTLED, the cost bucket cannot pay
# for the request, which it checks "before execution begins" (graphql-admin/rate-limits);
# ACCESS_DENIED, no credentials or scope for it ("Similar to 401 Unauthorized"); SHOP_INACTIVE,
# the shop is not active; MAX_COST_EXCEEDED, more than a single query may ask for, a limit
# "enforced before a query is executed". Not INTERNAL_SERVER_ERROR: "Other errors, such as a
# server error, can happen after the mutation has saved its changes." Nor any code not
# documented here.
SHOPIFY_REFUSED_BEFORE_RUNNING_CODES = frozenset({"THROTTLED", "ACCESS_DENIED", "SHOP_INACTIVE", "MAX_COST_EXCEEDED"})

# The mutations of the Shopify product push (_push_to_shopify), as the Admin API takes them
# from 2026-01 on: 2026-01 answers this app's requests for 2025-10. productCreate(product:)
# creates the product with one default variant; ProductCreateInput has no price and no SKU,
# so productVariantsBulkUpdate sets them on that variant. productDelete takes the product
# back when that fails.
_SHOPIFY_PRODUCT_CREATE = """
    mutation ProductCreate($product: ProductCreateInput!) {
        productCreate(product: $product) {
            product {
                id
                variants(first: 1) {
                    edges {
                        node { id }
                    }
                }
            }
            userErrors {
                field
                message
            }
        }
    }
"""
_SHOPIFY_DEFAULT_VARIANT_UPDATE = """
    mutation ProductVariantsBulkUpdate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
        productVariantsBulkUpdate(productId: $productId, variants: $variants) {
            productVariants { id }
            userErrors {
                field
                message
            }
        }
    }
"""
_SHOPIFY_PRODUCT_DELETE = """
    mutation ProductDelete($input: ProductDeleteInput!) {
        productDelete(input: $input) {
            deletedProductId
            userErrors {
                field
                message
            }
        }
    }
"""
_SHOPIFY_VARIANTS_WITH_SKU = """
    query VariantsWithSku($query: String!, $after: String) {
        productVariants(first: 100, after: $after, query: $query) {
            nodes {
                id
                sku
                product { id title }
            }
            pageInfo { hasNextPage endCursor }
        }
    }
"""
# Whether the shop still has a product: product(id:) is null for an id it does not have
# (_shopify_says_product_is_gone, and the check after a productDelete that failed).
_SHOPIFY_PRODUCT_STILL_IN_STORE = "query ProductStillInStore($id: ID!) { product(id: $id) { id } }"


def _push_lock_key(product_id: UUID, integration_id: UUID) -> int:
    """The advisory lock key of pushes of this product to this store: a signed 64-bit integer (Postgres' bigint)."""
    digest = hashlib.blake2b(f"product-push:{product_id}:{integration_id}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def _money_text(amount: object) -> str:
    """
    A price as Shopify's Money scalar takes it: a decimal string ("19.99"), never a float's
    repr and never exponent notation (Decimal("1E+1") is "10"). A float, which some callers
    hand in, is read from its shortest repr, as str() writes it. No price is "0", what the
    push has always sent for one.
    """
    if amount is None:
        return "0"
    value = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    return format(value, "f")


def _shopify_numeric_id(gid: object, resource: str) -> str | None:
    """'123' for gid://shopify/<resource>/123 (the form links store ids in); None for anything else."""
    prefix = f"gid://shopify/{resource}/"
    if not isinstance(gid, str) or not gid.startswith(prefix):
        return None
    numeric = gid[len(prefix) :]
    return numeric if numeric.isascii() and numeric.isdigit() else None


def _says_no_such_product(data: object) -> bool:
    """
    Whether the data of an answer to _SHOPIFY_PRODUCT_STILL_IN_STORE says that the shop has no
    such product: its `product` is there, and null. Nothing else does (no `product` field, an
    object, an answer with errors, which ShopifyService._graphql() raises for).
    """
    return isinstance(data, dict) and "product" in data and data["product"] is None


def _user_error_text(user_errors: object) -> str:
    """A mutation's userErrors as the push reports them: their messages, "; " between them."""
    messages = []
    if isinstance(user_errors, list):
        messages = [e["message"] for e in user_errors if isinstance(e, dict) and isinstance(e.get("message"), str)]
    return "; ".join(messages) or "Shopify refused the request"


def _is_graphql_answer_error(error: Exception) -> bool:
    """
    Whether `error` is what ShopifyService._graphql() raises for an answer Shopify gave: its
    top-level errors (ShopifyGraphQLError, but not ShopifyThrottledError, which callers name
    on their own), or an answer it cannot read (a plain ValueError with a fixed GRAPHQL_*
    message). Not one of ValueError's other subclasses (InvalidShopDomainError,
    StoreUrlNotAllowedError, json.JSONDecodeError: nothing was sent, or the answer is not JSON).
    """
    # Imported here like RetryableClient in the pushes: shopify_service needs core.* at import.
    from services.integration.shopify_service import ShopifyGraphQLError, ShopifyThrottledError

    if isinstance(error, ShopifyThrottledError):
        return False
    return isinstance(error, ShopifyGraphQLError) or type(error) is ValueError


def _shopify_refused_before_running(error: Exception) -> bool:
    """
    Whether top-level GraphQL errors say that Shopify refused the request before running any
    of it (BUG-470 follow-up): each error has a code (ShopifyGraphQLError.has_codeless_error
    is False), and every code is one of SHOPIFY_REFUSED_BEFORE_RUNNING_CODES. An error without
    a code, INTERNAL_SERVER_ERROR or a code not documented there says nothing of the kind.
    """
    # Imported here like RetryableClient in the pushes: shopify_service needs core.* at import.
    from services.integration.shopify_service import ShopifyGraphQLError

    return (
        isinstance(error, ShopifyGraphQLError)
        and bool(error.codes)
        and not error.has_codeless_error
        and all(code in SHOPIFY_REFUSED_BEFORE_RUNNING_CODES for code in error.codes)
    )


def _graphql_failure(error: Exception) -> str:
    """
    What a failed ShopifyService._graphql() call is reported as. Shopify's top-level GraphQL
    errors (ShopifyGraphQLError), and the answers _graphql() cannot read (a plain ValueError),
    are passed on as the push has always passed them on; anything else gets a fixed text (an
    exception's text can carry whatever the remote side sent). Shopify's rate limit
    (ShopifyThrottledError, a ShopifyGraphQLError) is named as such: it used to read "Shopify
    could not be reached".
    """
    # Imported here like RetryableClient in the pushes: shopify_service needs core.* at import.
    from services.integration.shopify_service import ShopifyThrottledError

    if isinstance(error, ShopifyThrottledError):
        return SHOPIFY_THROTTLED
    if _is_graphql_answer_error(error):
        return f"Shopify {error}"  # "Shopify GraphQL error: <Shopify's messages>"
    if isinstance(error, (json.JSONDecodeError, UnicodeDecodeError, httpx.DecodingError)):
        return "Shopify's answer could not be read"
    if isinstance(error, httpx.TimeoutException):
        return "Shopify did not answer in time"
    if isinstance(error, httpx.HTTPStatusError):
        return f"Shopify answered HTTP {error.response.status_code}"
    if isinstance(error, httpx.TransportError) and not isinstance(error, httpx.ConnectError):
        return "Shopify's answer did not come through"  # the connection broke after the request went out
    return "Shopify could not be reached"


def _shopify_create_may_have_run(error: Exception) -> bool:
    """
    Whether a productCreate that failed with `error` may have created the product all the
    same, out of the push's sight (BUG-470): True when the request may have reached Shopify
    and no answer came back that says how it went:
      * an HTTP status of 500 or more: Shopify could not complete a valid request, and a
        gateway (502, 504) answers without knowing what the shop did (usage/response-codes);
      * any other request error once a connection was made: no answer (ReadTimeout), or
        not all of it (ReadError, RemoteProtocolError, ...);
      * top-level GraphQL errors (ShopifyGraphQLError), unless their codes say that Shopify
        refused the request before running it (_shopify_refused_before_running). Shopify's
        reference (admin-graphql/2026-01, "Error handling") asks to check whether such a
        mutation made its change before retrying it: "If your query or its variables fail
        validation, then the mutation doesn't run. Other errors, such as a server error, can
        happen after the mutation has saved its changes." An error without a code says
        neither, nor does an answer _graphql() cannot read (a plain ValueError);
      * an answer that is not JSON at all.
    False when nothing was sent (no connection: httpx.ConnectError, which
    ShopLookupFailedError is, ConnectTimeout, PoolTimeout; a URL RetryableClient refused; an
    open circuit breaker), when Shopify refused the request before running it (an HTTP status
    below 500, a redirect PinnedTransport did not read, THROTTLED, top-level errors whose
    codes all say so), and for any other exception: none is Shopify's answer.
    """
    # Imported here like RetryableClient in the pushes: these modules need core.* at import.
    from services.integration.http_client import StoreAnswerRefusedError
    from services.integration.shopify_service import ShopifyThrottledError

    if isinstance(error, httpx.HTTPStatusError):
        return error.response.status_code >= 500
    if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout, StoreAnswerRefusedError)):
        return False
    if isinstance(error, httpx.RequestError):
        return True
    if isinstance(error, ShopifyThrottledError) or _shopify_refused_before_running(error):
        return False
    return _is_graphql_answer_error(error) or isinstance(error, (json.JSONDecodeError, UnicodeDecodeError))


class _TooManySimilarSkusError(Exception):
    """The store has more items with a SKU like the one asked for than are compared (SHOPIFY_SKU_SEARCH_PAGES)."""


class ProductSyncService:
    """
    Bi-directional product synchronization service.

    When a product is created in SSP:
    1. Check if user has active WooCommerce/Shopify integration
    2. Push product to the e-commerce platform
    3. Get back the external product ID
    4. Create ProductIntegrationLink to enable price sync

    Shopify requests go through ShopifyService._graphql(), with ShopifyService's API
    version: this service keeps no copy of it.
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_user_active_integration(
        self,
        user_id: UUID,
        platform: EcommercePlatform | None = None,
    ) -> Integration | None:
        """Get user's active integration, optionally filtered by platform."""
        stmt = select(Integration).where(
            Integration.user_id == user_id,
            Integration.status.in_([IntegrationStatus.ACTIVE, IntegrationStatus.ERROR]),
        )
        if platform:
            stmt = stmt.where(Integration.platform == platform)

        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def get_all_user_integrations(self, user_id: UUID) -> list[Integration]:
        """Get all active integrations for a user."""
        stmt = select(Integration).where(
            Integration.user_id == user_id,
            Integration.status.in_([IntegrationStatus.ACTIVE, IntegrationStatus.ERROR]),
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def push_product_to_store(
        self,
        product: Product,
        integration: Integration,
    ) -> dict[str, Any]:
        """
        Push a product from SSP to the e-commerce platform.

        Only an enabled link links the product to this store. When every link it has to
        the store is disabled, the store is asked before anything is created (see
        _push_over_stale_links).

        Pushes of one product to one store run one at a time (_wait_for_other_pushes), and
        each decides from the links as the one before left them: two at once (two tabs, a
        bulk run and a single sync) used to both read the same link and both create the
        product in the store. The session's transaction is committed before this returns,
        whatever the outcome (_end_push_transaction).

        Returns:
            dict with success, external_product_id, error, link_id; on success also
            action: "already_linked", "relinked" (the store still had the product),
            "created" or "replaced" (pushed again in place of a product the store no
            longer has). One failure carries a link_id too: error_code
            PRODUCT_INCOMPLETE, a Shopify product created without its price and SKU that
            could not be deleted again, linked so that nothing creates it twice.
            A store whose saved credentials cannot be read is set to ERROR, as one to
            reconnect (record_reconnect_required), and nothing is sent. One that was
            reconnected since `integration` was read is asked again, with the new token.
        """
        product_id, integration_id = product.id, integration.id  # an error can leave the two unreadable
        async with store_turn(self.db):  # the lock keeps a connection while the store answers
            try:
                await self._wait_for_other_pushes(product_id, integration_id)
                result = await self._gone_meanwhile(product, integration)
                if result is None:
                    result = await self._push_or_ask_for_a_reconnect(product, integration)
            except Exception as e:
                logger.error(f"Failed to push product {product_id} to store: {type(e).__name__}")
                # A fixed text: the exception can carry SQL or a remote answer.
                result = {
                    "success": False,
                    "error": "Could not push the product to the store",
                    "error_code": "PUSH_FAILED",
                }
            await self._end_push_transaction(product_id, integration_id)
        return result

    async def _push_or_ask_for_a_reconnect(
        self, product: Product, integration: Integration, *, first_try: bool = True
    ) -> dict[str, Any]:
        """
        _push_holding_lock; when the store's saved credentials cannot be used, the store is set
        to ERROR (push_product_to_store commits). That reads the store again: when it is ACTIVE
        with another token by now, the push is tried once more, as nothing was created yet.
        """
        try:
            return await self._push_holding_lock(product, integration)
        except CredentialsInvalidError:
            logger.error("Push to integration %s: its saved credentials cannot be used", integration.id)
            recorded = await record_reconnect_required(self.db, integration)
        if first_try and not recorded and integration.status == IntegrationStatus.ACTIVE:
            return await self._push_or_ask_for_a_reconnect(product, integration, first_try=False)
        return {
            "success": False,
            "error": CREDENTIALS_UNREADABLE,
            "error_code": CredentialsInvalidError.DEFAULT_MESSAGE,
        }

    async def _push_holding_lock(self, product: Product, integration: Integration) -> dict[str, Any]:
        """push_product_to_store's work, done while no other push of this product to this store runs."""
        existing_link = await self._get_existing_link(product.id, integration.id)
        if existing_link is not None and not existing_link.sync_enabled:
            # _get_existing_link returns any one link: look at all of them.
            links = await self._get_links(product.id, integration.id)
            existing_link = next((link for link in links if link.sync_enabled), None)
            stale_links = [link for link in links if not link.sync_enabled]
            if existing_link is None and stale_links:
                return await self._push_over_stale_links(product, integration, stale_links)
        if existing_link:
            logger.info(f"Product {product.id} already linked to integration {integration.id}")
            return self._already_linked(existing_link)

        result = await self._create_store_product(product, integration)
        if not self._names_a_store_product(result):
            return result

        link = await self._create_integration_link(
            product_id=product.id,
            integration_id=integration.id,
            external_product_id=result["external_product_id"],
            external_variant_id=result.get("external_variant_id"),
            external_price=self._pushed_price(product, result),
        )

        result["link_id"] = str(link.id)
        if not result["success"]:
            return result  # linked, and still reported as failed (SHOPIFY_PRODUCT_INCOMPLETE)
        result["action"] = "created"
        logger.info(
            f"Successfully pushed product {product.id} to {integration.platform.value}, "
            f"external_id={result['external_product_id']}"
        )
        return result

    async def _wait_for_other_pushes(self, product_id: UUID, integration_id: UUID) -> None:
        """
        Take the lock pushes of this product to this store share: a Postgres
        transaction-level advisory lock. This waits while another push holds it, and keeps
        it until this session's transaction ends, which is after the push has committed
        the link it writes; read committed (Postgres' default) then shows the next push
        that link. Taken before the links are read, so that every push decides from the
        links as the push before it left them.
        """
        # Imported here: tests/test_product_sync_service.py imports this module with an
        # empty stand-in for the sqlalchemy package, which has no text().
        from sqlalchemy import text

        await self.db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": _push_lock_key(product_id, integration_id)},
        )

    async def _gone_meanwhile(self, product: Product, integration: Integration) -> dict[str, Any] | None:
        """
        Read both again, as they are stored now: the caller may have read them minutes ago, before
        this push had its turn or, in a bulk run, before all the pushes ahead of it (BUG-726).
        Answers why nothing is pushed any more: the product or the store is gone, or the store was
        disconnected. None when the push goes on, with what is stored now.
        """
        if await self.db.get(Product, product.id, populate_existing=True) is None:
            return {"success": False, "error": "Product not found", "error_code": "PRODUCT_NOT_FOUND"}
        if await self.db.get(Integration, integration.id, populate_existing=True) is None:
            return {"success": False, "error": "Integration not found", "error_code": "INTEGRATION_NOT_FOUND"}
        if integration.status not in (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR):
            return {"success": False, "error": "Integration is not active", "error_code": "INTEGRATION_NOT_ACTIVE"}
        return None

    async def _end_push_transaction(self, product_id: UUID, integration_id: UUID) -> None:
        """
        End the transaction the push lock was taken in, which lets the next push of this
        product to this store go on. A bulk run must not keep one product's lock while it
        pushes the next: two runs could then each wait for a lock the other one holds.

        COMMIT, not ROLLBACK: the outcomes that write a link have committed it already and
        the others wrote nothing, while a rollback would expire every object of the
        session, the caller's product and integration included, which an AsyncSession
        cannot load again when the caller reads them. A transaction an error has aborted,
        Postgres rolls back when asked to commit it. Not done when the push is cancelled:
        closing the session rolls the transaction back then.
        """
        try:
            await self.db.commit()
        except Exception as e:
            # The session's owner ends the transaction, and with it the lock, when it closes the session.
            logger.error(
                "Could not end the push transaction of product %s and integration %s: %s",
                product_id,
                integration_id,
                type(e).__name__,
            )

    async def _push_to_woocommerce(
        self,
        product: Product,
        integration: Integration,
    ) -> dict[str, Any]:
        """
        Push product to WooCommerce via REST API (WooCommerce still uses REST).

        The one WooCommerce request that does not go through RetryableClient (a retried
        POST could create the product twice), so it applies the same checks itself
        before sending the merchant's API keys: the form of the URL, then the client
        RetryableClient uses (http_client.store_api_client), whose transport sends only
        to an address it has just checked. What the store answers is not passed on as
        text: the caller gets fixed messages.

        FIXED (2026-11-30): the API keys are read the way every other WooCommerce call
        reads them (woocommerce_service.parse_credentials: "key:secret", as POST
        /woocommerce/connect stores them). This used to look for "key|secret", which no
        code path ever stored, found none and sent the whole stored value as the user
        name with an empty password, so the push never authenticated.

        FIXED (2026-12-01): the push used its own httpx client, which resolved the store's
        host again after the check had resolved it: a DNS server that answered the second
        lookup with an internal address got the keys. Now one lookup decides both.
        """
        # Imported here like RetryableClient below: these modules need core.* at import.
        from services.integration.http_client import (
            StoreUrlNotAllowedError,
            ensure_request_shape,
            store_api_client,
        )
        from services.integration.woocommerce_service import (
            ERROR_URL_NOT_ALLOWED,
            WooCommerceService,
            parse_credentials,
        )

        # CredentialsInvalidError is push_product_to_store's to handle.
        api_keys = credential_reader(integration, decrypt_token)(integration.access_token_encrypted)
        if refusal := await self._woocommerce_still_has_it(product, integration):
            return refusal
        try:
            consumer_key, consumer_secret = parse_credentials(api_keys)

            # The base URL every other WooCommerce call uses (scheme added when the
            # merchant typed none), then the checks every other WooCommerce call gets:
            # the form here, the addresses in the client's transport.
            store_url = WooCommerceService().normalize_store_url(integration.store_url)
            api_url = f"{store_url}/wp-json/wc/v3/products"
            ensure_request_shape("woocommerce", api_url)

            wc_product = {
                "name": product.name,
                "type": "simple",
                "regular_price": str(product.current_price) if product.current_price else "0",
                "description": product.description or "",
                "short_description": product.description[:200] if product.description else "",
                "sku": product.sku or "",
                "manage_stock": False,
                "status": "publish" if product.is_active else "draft",
            }

            if product.category:
                wc_product["categories"] = [{"name": product.category}]

            async with store_api_client("woocommerce", 30.0) as client:
                response = await client.post(
                    api_url,
                    json=wc_product,
                    auth=(consumer_key, consumer_secret),
                    headers={"Content-Type": "application/json"},
                )

                if response.status_code == 201:
                    data = response.json()
                    external_id = data.get("id") if isinstance(data, dict) else None
                    if isinstance(external_id, bool) or not isinstance(external_id, int):
                        # WooCommerce product ids are integers. The id is stored and
                        # later becomes part of request paths, so nothing else is taken.
                        return {
                            "success": False,
                            "error": "WooCommerce returned an unexpected answer",
                            "error_code": "API_ERROR",
                        }
                    permalink = data.get("permalink")
                    if not (isinstance(permalink, str) and permalink.startswith(("https://", "http://"))):
                        permalink = None  # shown to the merchant as a link
                    return {
                        "success": True,
                        "external_product_id": str(external_id),
                        "external_url": permalink,
                        "platform": "woocommerce",
                    }
                elif response.status_code == 401:
                    return {
                        "success": False,
                        "error": "Invalid WooCommerce credentials",
                        "error_code": "INVALID_CREDENTIALS",
                    }
                elif response.status_code == 400:
                    # The store's message decides which fixed text is returned; it is
                    # not returned itself.
                    try:
                        error_msg = str(response.json().get("message", ""))
                    except (ValueError, AttributeError):
                        error_msg = ""
                    if "sku" in error_msg.lower() and "duplicate" in error_msg.lower():
                        return {
                            "success": False,
                            "error": f"A product with SKU '{product.sku}' already exists in WooCommerce",
                            "error_code": "DUPLICATE_SKU",
                        }
                    return {
                        "success": False,
                        "error": "WooCommerce rejected the product",
                        "error_code": "BAD_REQUEST",
                    }
                else:
                    return {
                        "success": False,
                        "error": "WooCommerce returned an error",
                        "error_code": "API_ERROR",
                    }

        except StoreUrlNotAllowedError:
            logger.warning(f"WooCommerce push refused for integration {integration.id}: store URL not allowed")
            return {"success": False, "error": ERROR_URL_NOT_ALLOWED, "error_code": "INVALID_STORE_URL"}
        except httpx.TimeoutException:
            return {
                "success": False,
                "error": "WooCommerce store not responding (timeout)",
                "error_code": "TIMEOUT",
            }
        except Exception as e:
            # The class only: the text of an exception raised around the merchant's keys
            # is not something to put in the log.
            logger.error("WooCommerce push error for integration %s: %s", integration.id, type(e).__name__)
            return {
                "success": False,
                "error": "Could not push the product to WooCommerce",
                "error_code": "UNKNOWN_ERROR",
            }

    async def _woocommerce_still_has_it(self, product: Product, integration: Integration) -> dict[str, Any] | None:
        """
        Why a product is not created again: a sync made its SKU of the id of an item without one, and the
        store still has that item, or does not say (BUG-842). None for every other product.

        Ids repeat between WooCommerce stores: an item with another name is not the product's.
        """
        made_of = _SKU_FROM_WOOCOMMERCE_ID.fullmatch(product.sku or "")
        if made_of is None:
            return None
        state, item = await self._store_product_state(integration, made_of[1])
        if state == STORE_ANSWER_UNCLEAR:
            return {
                "success": False,
                "error": (
                    "Could not check whether the store already has this product. Nothing was created: try again later."
                ),
                "error_code": "STORE_CHECK_FAILED",
            }
        if state == STORE_HAS_PRODUCT and (item.title or "").split() == product.name.split():
            return {
                "success": False,
                "error": f"This product already exists in WooCommerce: {product.name}",
                "error_code": "DUPLICATE_SKU",
            }
        return None

    async def _push_to_shopify(
        self,
        product: Product,
        integration: Integration,
    ) -> dict[str, Any]:
        """
        Create the product in the merchant's Shopify store (GraphQL Admin API).

        FIXED (2026-12-11, BUG-469): Shopify answers this app's requests for 2025-10 from
        2026-01, where productCreate's `input: ProductInput` is deprecated and ProductInput
        has neither `variants` nor `bodyHtml`: what this sent was refused for every product.
        Now, as Shopify's 2026-01 documentation describes it:
          0. productVariants(query: "sku:..."): an item of the store with the product's SKU ends
             the push (error_code DUPLICATE_SKU, as for WooCommerce). So does a question that
             Shopify does not answer: nothing is created without knowing (BUG-667).
          1. productCreate(product: ProductCreateInput): title, descriptionHtml,
             productType, status. Shopify creates the product with one default variant.
             Not sent again after a failure that may have come after Shopify created the
             product: that would put a second copy in the store that nothing links (BUG-470;
             the WooCommerce push is not retried for the same reason). The merchant is told
             to check the store instead (_shopify_create_failed). Sent once more only when
             Shopify throttled it, which Shopify does before it runs anything.
          2. productVariantsBulkUpdate on that variant: its price, as a decimal string, and
             its SKU (inventoryItem.sku). ProductCreateInput has no field for either.
          3. Only when step 2 fails: productDelete of the product step 1 created, so that the
             store keeps nothing half made and the push can be tried again (error_code
             VARIANT_UPDATE_FAILED). A delete that does not confirm it is followed by
             product(id:), and a null product counts as deleted (_shopify_delete_product).
             When Shopify does not delete it either, the result carries the product's ids
             (error_code PRODUCT_INCOMPLETE) and the caller links it all the same
             (_names_a_store_product): it is then linked, not an orphan, and the next push
             does not create another one.
        userErrors are checked on every mutation, and each request Shopify throttles is sent
        once more after the wait the store's cost bucket needs (_shopify_graphql).

        The requests go through ShopifyService._graphql(): ShopifyService's URL, API version
        (this service keeps no copy of it) and shop-host check, and its warning for an
        answer served by another API version (BUG-463).

        Returns success, external_product_id and external_variant_id (numeric, as links
        store them) and platform; or success False with error and error_code.
        """
        from services.integration.http_client import RetryableClient
        from services.integration.retry import RetryConfig

        shopify = self._shopify_service()
        try:
            # ShopifyService's rule, which _graphql() applies again to every request: the
            # access token below is sent to <name>.myshopify.com and nowhere else.
            shop_domain = shopify._get_shop_domain(integration.store_url)
        except InvalidShopDomainError:
            logger.warning(f"Shopify push refused for integration {integration.id}: not a Shopify shop domain")
            return {
                "success": False,
                "error": InvalidShopDomainError.MESSAGE,
                "error_code": "INVALID_STORE_URL",
            }

        try:
            access_token = await get_access_token(
                self.db, integration, decrypt=credential_reader(integration, decrypt_token)
            )
        except CredentialsInvalidError:
            raise  # push_product_to_store's to handle
        except TokenRefreshUnavailableError:
            logger.warning("Shopify push for integration %s: its access token cannot be renewed now", integration.id)
            return {"success": False, "error": ACCESS_NOT_RENEWED, "error_code": "TOKEN_REFRESH_UNAVAILABLE"}
        except Exception as e:
            logger.error("Shopify push for integration %s: no access token now (%s)", integration.id, type(e).__name__)
            return self._shopify_push_failed()

        sku = (product.sku or "").strip()
        if sku:
            try:
                async with RetryableClient(
                    integration.store_url, "shopify", shopify.retry_config, timeout=10.0
                ) as client:
                    title = await self._shopify_item_with_sku(shopify, client, shop_domain, access_token, sku)
            except _TooManySimilarSkusError:
                return {
                    "success": False,
                    "error": (
                        "The store has too many items with a similar SKU to check them all. Nothing was created. "
                        'Add the product in Shopify, then link it with "Fix Now" under Integrations.'
                    ),
                    "error_code": "STORE_CHECK_FAILED",
                }
            except Exception as e:
                logger.warning(
                    "Shopify push for integration %s: could not ask for the SKU (%s), nothing created",
                    integration.id,
                    type(e).__name__,
                )
                return self._shopify_refusal(e) or {
                    "success": False,
                    "error": (
                        "Could not check whether the store already has an item with this SKU. "
                        "Nothing was created: try again later."
                    ),
                    "error_code": "STORE_CHECK_FAILED",
                }
            if title is not None:
                return {
                    "success": False,
                    "error": f"An item with SKU '{sku}' already exists in Shopify: {title}",
                    "error_code": "DUPLICATE_SKU",
                }

        # No vendor: a product has none, and ProductCreateInput.vendor is optional (a String,
        # not String!, in 2026-01 and later). It used to be sent as "".
        product_input = {
            "title": product.name,
            "descriptionHtml": product.description or "",
            "productType": product.category or "",
            "status": "ACTIVE" if product.is_active else "DRAFT",
        }
        # What the default variant gets, worked out before anything is created.
        variant_fields: dict[str, Any] = {"price": _money_text(product.current_price)}
        if product.sku:
            variant_fields["inventoryItem"] = {"sku": product.sku}
        try:
            async with RetryableClient(
                integration.store_url, "shopify", RetryConfig(max_retries=0), timeout=30.0
            ) as client:
                data = await self._shopify_graphql(
                    shopify, client, shop_domain, access_token, _SHOPIFY_PRODUCT_CREATE, {"product": product_input}
                )
        except Exception as e:
            return self._shopify_create_failed(e, product, integration)

        created = data.get("productCreate") if isinstance(data, dict) else None
        if not isinstance(created, dict):
            created = {}
        product_data = created.get("product")
        product_gid = product_data.get("id") if isinstance(product_data, dict) else None
        external_product_id = _shopify_numeric_id(product_gid, "Product")
        if external_product_id is None:
            if created.get("userErrors"):
                return {"success": False, "error": _user_error_text(created["userErrors"]), "error_code": "API_ERROR"}
            return {
                "success": False,
                "error": "Shopify returned no product data",
                "error_code": "API_ERROR",
            }

        # The product exists in the store from here on: whatever happens next, the result says so.
        variant_gid = self._first_variant_gid(product_data)
        external_variant_id = _shopify_numeric_id(variant_gid, "ProductVariant")
        try:
            problem, deleted = await self._complete_or_remove_shopify_product(
                shopify,
                integration,
                shop_domain,
                access_token,
                product_gid,
                variant_gid if external_variant_id is not None else None,
                variant_fields,
                created.get("userErrors"),
            )
        except Exception as e:
            logger.error(
                "Shopify push of product %s (integration %s) stopped after productCreate: %s",
                product.id,
                integration.id,
                type(e).__name__,
            )
            problem, deleted = "the push stopped halfway", False

        if problem is None:
            return {
                "success": True,
                "external_product_id": external_product_id,
                "external_variant_id": external_variant_id,
                "platform": "shopify",
            }
        if deleted:
            logger.warning(
                "Shopify product %s for product %s (integration %s) got no price and SKU and was deleted again",
                external_product_id,
                product.id,
                integration.id,
            )
            return {
                "success": False,
                "error": (
                    "Shopify created the product but did not take its price and SKU, so it was "
                    f"removed from the store again: {problem}"
                ),
                "error_code": SHOPIFY_PRODUCT_REMOVED,
            }
        logger.error(
            "Shopify product %s for product %s (integration %s) got no price and SKU and could not be deleted "
            "again: it is linked as it is",
            external_product_id,
            product.id,
            integration.id,
        )
        return {
            "success": False,
            "error": (
                f"Shopify created the product but did not take its price and SKU ({problem}), and it could not "
                "be removed again. It is linked to this product: check its price and SKU in Shopify."
            ),
            "error_code": SHOPIFY_PRODUCT_INCOMPLETE,
            "external_product_id": external_product_id,
            "external_variant_id": external_variant_id,
            "platform": "shopify",
        }

    async def _shopify_item_with_sku(
        self,
        shopify: "ShopifyService",
        client: "RetryableClient",
        shop_domain: str,
        access_token: str,
        sku: str,
    ) -> str | None:
        """
        The title of an item of the store that has this SKU, or that a sync gave this SKU
        because it has none (_SKU_FROM_SHOPIFY_ID); None when there is no such item.

        Shopify's search also finds SKUs that only contain the one asked for, so each one is
        compared, without regard to case, as WooCommerce does. Raises for an answer that does
        not say, and _TooManySimilarSkusError past SHOPIFY_SKU_SEARCH_PAGES.
        """
        search = 'sku:"{}"'.format(sku.replace("\\", "\\\\").replace('"', '\\"'))
        gids: set[str] = set()
        if from_id := _SKU_FROM_SHOPIFY_ID.fullmatch(sku):
            search += f" OR id:{from_id[1]} OR product_id:{from_id[1]}"
            gids = {f"gid://shopify/{resource}/{from_id[1]}" for resource in ("ProductVariant", "Product")}

        after: str | None = None
        for _ in range(SHOPIFY_SKU_SEARCH_PAGES):
            data = await self._shopify_graphql(
                shopify,
                client,
                shop_domain,
                access_token,
                _SHOPIFY_VARIANTS_WITH_SKU,
                {"query": search, "after": after},
            )
            found = data["productVariants"]
            for variant in found["nodes"]:
                same_sku = (variant["sku"] or "").strip().lower() == sku.lower()
                if same_sku or gids & {variant["id"], variant["product"]["id"]}:
                    return str(variant["product"]["title"])
            if not found["pageInfo"]["hasNextPage"]:
                return None
            after = found["pageInfo"]["endCursor"]
        raise _TooManySimilarSkusError

    async def _complete_or_remove_shopify_product(
        self,
        shopify: "ShopifyService",
        integration: Integration,
        shop_domain: str,
        access_token: str,
        product_gid: str,
        variant_gid: str | None,
        variant_fields: dict[str, Any],
        create_errors: object,
    ) -> tuple[str | None, bool]:
        """
        Finish the product productCreate has just made: (None, False) once its default
        variant has the product's price and SKU (variant_fields). Otherwise the product is
        deleted again, and the answer is (what went wrong, whether Shopify deleted it).
        userErrors productCreate sent next to a product it did create are such a failure too.

        Both requests are retried as ShopifyService retries its own, with the timeout of its
        price update (ShopifyPricingMixin.update_price): sending either twice does no harm.
        Each is also sent once more when Shopify throttled it (_shopify_graphql): a throttled
        variant update no longer deletes the product it was about to complete. So is the
        product(id:) query that follows a delete Shopify did not confirm
        (_shopify_delete_product).
        """
        from services.integration.http_client import RetryableClient

        async with RetryableClient(integration.store_url, "shopify", shopify.retry_config, timeout=10.0) as client:
            if create_errors:
                problem = _user_error_text(create_errors)
            elif variant_gid is None:
                problem = "Shopify created the product without a variant"
            else:
                problem = await self._shopify_price_default_variant(
                    shopify, client, shop_domain, access_token, product_gid, variant_gid, variant_fields
                )
            if problem is None:
                return None, False
            return problem, await self._shopify_delete_product(shopify, client, shop_domain, access_token, product_gid)

    @staticmethod
    def _shopify_push_failed() -> dict[str, Any]:
        """A Shopify push that failed before anything was created, for a reason told only in the log: a fixed text."""
        return {
            "success": False,
            "error": "Could not push the product to Shopify",
            "error_code": "UNKNOWN_ERROR",
        }

    @staticmethod
    def _shopify_refusal(error: Exception) -> dict[str, Any] | None:
        """
        The result of a push whose request Shopify refused for the access token (HTTP 401) or
        for its rate limit; None for any other failure. Shopify checks both before it runs a
        request: nothing was created.
        """
        # Imported here like RetryableClient in the pushes: shopify_service needs core.* at import.
        from services.integration.shopify_service import ShopifyThrottledError

        status_code = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
        if status_code == 401:
            return {
                "success": False,
                "error": "Invalid Shopify credentials",
                "error_code": "INVALID_CREDENTIALS",
            }
        if isinstance(error, ShopifyThrottledError) or status_code == 429:
            return {
                "success": False,
                "error": f"{SHOPIFY_THROTTLED}, so the product was not created. Try again later.",
                "error_code": SHOPIFY_RATE_LIMITED,
            }
        return None

    @staticmethod
    def _shopify_create_failed(error: Exception, product: Product, integration: Integration) -> dict[str, Any]:
        """
        The result of a productCreate that failed with `error` (sent once more first if it
        was throttled, see _shopify_graphql):
          * HTTP 401: INVALID_CREDENTIALS;
          * throttled again, or HTTP 429 (Shopify's limit on new variants a day):
            RATE_LIMITED. Shopify checks both before it runs a request: nothing was created;
          * a failure after which the store may have the product (_shopify_create_may_have_run):
            the error tells the merchant to check the store before pushing again
            (SHOPIFY_PRODUCT_MAY_EXIST). The push never got the product's id, so it links
            nothing, and pushing again would put a second copy in the store (BUG-470).
            TIMEOUT for a timeout, API_ERROR for Shopify's top-level errors (passed on as
            before), OUTCOME_UNKNOWN for the rest;
          * top-level errors whose codes say that Shopify refused the create before running
            it (_shopify_refused_before_running: ACCESS_DENIED, SHOP_INACTIVE,
            MAX_COST_EXCEEDED): API_ERROR with Shopify's messages as before, without that
            warning, since nothing was created (BUG-470 follow-up);
          * anything else (nothing sent, or refused): UNKNOWN_ERROR with a fixed text.
        """
        status_code = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
        refusal = ProductSyncService._shopify_refusal(error)
        if refusal:
            logger.warning(
                "Shopify push for integration %s: productCreate refused (%s %s), nothing created",
                integration.id,
                type(error).__name__,
                status_code or "",
            )
            return refusal
        # The class (and HTTP status) only, below: the text can carry what the remote side sent.
        if _shopify_create_may_have_run(error):
            logger.warning(
                "Shopify productCreate for product %s (integration %s) failed with %s %s: "
                "the store may have the product, and nothing links it",
                product.id,
                integration.id,
                type(error).__name__,
                status_code or "",
            )
            if isinstance(error, httpx.TimeoutException):
                error_code = "TIMEOUT"
            elif _is_graphql_answer_error(error):
                error_code = "API_ERROR"
            else:
                error_code = SHOPIFY_CREATE_OUTCOME_UNKNOWN
            reason = _graphql_failure(error).rstrip(". ")
            return {"success": False, "error": f"{reason}. {SHOPIFY_PRODUCT_MAY_EXIST}", "error_code": error_code}
        if _shopify_refused_before_running(error):
            logger.warning(
                "Shopify refused productCreate for product %s (integration %s) before running it "
                "(top-level GraphQL errors): nothing created",
                product.id,
                integration.id,
            )
            return {"success": False, "error": _graphql_failure(error), "error_code": "API_ERROR"}
        logger.error(
            "Shopify push error for integration %s: %s %s", integration.id, type(error).__name__, status_code or ""
        )
        return ProductSyncService._shopify_push_failed()

    @staticmethod
    def _shopify_service() -> "ShopifyService":
        # Imported here like RetryableClient in the pushes: these modules need core.* at import.
        from services.integration.shopify_service import ShopifyService

        return ShopifyService()

    @staticmethod
    def _first_variant_gid(product_data: dict) -> object:
        """The id of the first variant in a product answer's variants(first: 1) connection, if any."""
        variants = product_data.get("variants")
        edges = variants.get("edges") if isinstance(variants, dict) else None
        first = edges[0] if isinstance(edges, list) and edges and isinstance(edges[0], dict) else {}
        node = first.get("node")
        return node.get("id") if isinstance(node, dict) else None

    async def _shopify_price_default_variant(
        self,
        shopify: "ShopifyService",
        client: "RetryableClient",
        shop_domain: str,
        access_token: str,
        product_gid: str,
        variant_gid: str,
        variant_fields: dict[str, Any],
    ) -> str | None:
        """
        Set the price and SKU (variant_fields: price, and inventoryItem.sku when the product
        has one) of the default variant productCreate gave the product. None when Shopify
        took them; else what went wrong. Setting both to the same values twice changes
        nothing, so this request is retried like any price update.
        """
        variant = {"id": variant_gid, **variant_fields}
        _, problem = await self._run_shopify_mutation(
            shopify,
            client,
            shop_domain,
            access_token,
            _SHOPIFY_DEFAULT_VARIANT_UPDATE,
            {"productId": product_gid, "variants": [variant]},
            "productVariantsBulkUpdate",
        )
        return problem

    async def _shopify_delete_product(
        self,
        shopify: "ShopifyService",
        client: "RetryableClient",
        shop_domain: str,
        access_token: str,
        product_gid: str,
    ) -> bool:
        """
        Delete the product this push has just created (and nothing else: product_gid is the
        id productCreate answered with). True when Shopify says it deleted that product, or,
        after a delete it did not confirm, when Shopify answers that it has no such product
        (product(id:) is null). False otherwise: the store may still have it.

        BUG-470 follow-up: the delete is retried like every request after productCreate
        (RetryableClient). When the first one went through and its answer was lost (a 502, a
        connection that broke), the retry answers "Product does not exist", which read as a
        failed delete: the push returned the ids of a product it had deleted
        (PRODUCT_INCOMPLETE), and its caller linked a product the store no longer has.
        """
        payload, _ = await self._run_shopify_mutation(
            shopify,
            client,
            shop_domain,
            access_token,
            _SHOPIFY_PRODUCT_DELETE,
            {"input": {"id": product_gid}},
            "productDelete",
        )
        if payload is not None and payload.get("deletedProductId") == product_gid:
            return True
        try:
            data = await self._shopify_graphql(
                shopify, client, shop_domain, access_token, _SHOPIFY_PRODUCT_STILL_IN_STORE, {"id": product_gid}
            )
        except Exception as e:
            # No answer is no "gone": the product stays one the store may have. The class (and
            # HTTP status) only: the text can carry what the remote side sent.
            status_code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else ""
            logger.warning(
                "Shopify product %s: the check after a failed productDelete failed: %s %s",
                product_gid,
                type(e).__name__,
                status_code,
            )
            return False
        if _says_no_such_product(data):
            logger.info(
                "Shopify product %s: productDelete was not confirmed, and the shop has no such product", product_gid
            )
            return True
        return False

    @staticmethod
    async def _run_shopify_mutation(
        shopify: "ShopifyService",
        client: "RetryableClient",
        shop_domain: str,
        access_token: str,
        document: str,
        variables: dict[str, Any],
        field: str,
    ) -> tuple[dict | None, str | None]:
        """
        One mutation through ShopifyService._graphql() (sent once more if Shopify throttled
        it, see _shopify_graphql): (its payload, None) when Shopify answered without errors
        and without userErrors, else (None, what went wrong). A failure is returned, not
        raised: the push decides what it means.
        """
        try:
            data = await ProductSyncService._shopify_graphql(
                shopify, client, shop_domain, access_token, document, variables
            )
        except Exception as e:
            status_code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else ""
            logger.warning("Shopify %s failed: %s %s", field, type(e).__name__, status_code)
            return None, _graphql_failure(e)
        payload = data.get(field) if isinstance(data, dict) else None
        if not isinstance(payload, dict):
            logger.warning("Shopify %s: the answer has no %s object", field, field)
            return None, "Shopify's answer did not say whether it was done"
        if payload.get("userErrors"):
            return None, _user_error_text(payload["userErrors"])
        return payload, None

    @staticmethod
    async def _shopify_graphql(
        shopify: "ShopifyService",
        client: "RetryableClient",
        shop_domain: str,
        access_token: str,
        document: str,
        variables: dict[str, Any],
    ) -> dict:
        """
        ShopifyService._graphql(), sent once more when Shopify throttled it; a second
        ShopifyThrottledError is raised.

        Safe for every request of the push, productCreate included: Shopify checks the
        store's cost bucket before it runs any part of a request (apps/build/apis/
        graphql-admin/rate-limits, "Requested and actual cost"), so a throttled one did
        nothing. _graphql() has marked the store as rate limited until the bucket can
        pay for it, and RetryableClient makes the second request wait that long first (at
        most rate_limit.MAX_WAIT_SECONDS). Throttling is how this process learns of a bucket
        another one emptied (a sync in a Celery worker): each keeps its own rate-limit state.
        """
        # Imported here like RetryableClient in the pushes: shopify_service needs core.* at import.
        from services.integration.shopify_service import ShopifyThrottledError

        try:
            return await shopify._graphql(client, shop_domain, access_token, document, variables)
        except ShopifyThrottledError:
            logger.info(
                "Shopify throttled a request of the product push for shop %s: sending it once more", shop_domain
            )
            return await shopify._graphql(client, shop_domain, access_token, document, variables)

    # ─── Internal helpers ────────────────────────────────────────

    async def _get_existing_link(
        self,
        product_id: UUID,
        integration_id: UUID,
        external_variant_id: str | None = None,
    ) -> ProductIntegrationLink | None:
        """Find existing link, optionally for a specific variant.

        FIX: Added external_variant_id param. Without it, for a product with
        3 variant links, this returns an arbitrary one — which could cause
        link_existing_product to overwrite the wrong variant's link.

        The link as the database has it now, also when this session loaded it before
        (populate_existing): a push decides from it once it holds the push lock.
        """
        stmt = (
            select(ProductIntegrationLink)
            .where(
                ProductIntegrationLink.product_id == product_id,
                ProductIntegrationLink.integration_id == integration_id,
            )
            .execution_options(populate_existing=True)
        )
        if external_variant_id is not None:
            stmt = stmt.where(ProductIntegrationLink.external_variant_id == external_variant_id)

        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def _create_integration_link(
        self,
        product_id: UUID,
        integration_id: UUID,
        external_product_id: str,
        external_variant_id: str | None = None,
        external_price: float | None = None,
    ) -> ProductIntegrationLink:
        """
        Link the product to a store item that a push has just created. When the store's webhook, or a
        sync, has linked the item before, the product gets that link (_take_over_link).

        FIX: external_price uses float (matching model field), not Decimal.
        FIX: Removed last_synced_at — field doesn't exist on model.
              Model has last_price_pull_at instead.
        """
        # Imported here: see _wait_for_other_pushes.
        from sqlalchemy.exc import IntegrityError

        now = datetime.now(UTC)
        values = {
            "product_id": product_id,
            # FIX: Model field is Optional[float], not Decimal
            "external_price": external_price,
            "sync_enabled": True,
            # FIX: Was last_synced_at which doesn't exist on model.
            # Correct field is last_price_pull_at.
            "last_price_pull_at": now,
            "updated_at": now,
        }
        link = ProductIntegrationLink(
            integration_id=integration_id,
            external_product_id=external_product_id,
            external_variant_id=external_variant_id,
            **values,
        )
        try:
            async with self.db.begin_nested():
                self.db.add(link)
        except IntegrityError:
            async with self.db.begin_nested():
                link = await self._take_over_link(integration_id, external_product_id, external_variant_id, values)
            if link is None:
                raise  # it was not the item: the product or the store is gone
        await self.db.commit()
        await self.db.refresh(link)
        return link

    async def _take_over_link(
        self,
        integration_id: UUID,
        external_product_id: str,
        external_variant_id: str | None,
        values: dict[str, Any],
    ) -> ProductIntegrationLink | None:
        """
        Give the link of an item that a push has just created these values, its product among them;
        None when the item has none (BUG-841).
        """
        item = (integration_id, external_product_id, external_variant_id)
        link = await self._link_of_item(*item)
        its_product = None
        if link is not None and link.product_id != values["product_id"]:
            # The product before its link, as everyone who writes both locks them; then the link as it is now.
            lock = {"populate_existing": True, "with_for_update": {"key_share": True}}
            its_product = await self.db.get(Product, link.product_id, **lock)
            link = await self._link_of_item(*item)
        if link is None:
            return None
        for name, value in values.items():
            setattr(link, name, value)
        await self.db.flush()
        if its_product is not None:
            await self._delete_a_copy(its_product, link)
        return link

    async def _delete_a_copy(self, product: Product, link: ProductIntegrationLink) -> None:
        """
        Delete the product that had this link, when the store's webhook or a sync has made it of the item,
        seconds ago: the item had no link and no SKU yet. Without a link, the next push of all products would
        create a second item of it. Every other product stays, and so does one that cannot be deleted now.
        """
        # Imported here: see _wait_for_other_pushes; tests/test_product_sync_service.py has stand-ins for the models.
        from sqlalchemy.exc import SQLAlchemyError

        from services.products.cascade_delete import cascade_delete_product

        product_id = product.id
        # As ProductSyncHandler._generate_sku makes them
        made_up_skus = {
            f"{platform.value.upper()}-{store_id}"
            for platform in EcommercePlatform
            for store_id in (link.external_product_id, link.external_variant_id)
            if store_id
        }
        made_with_the_link = abs(link.created_at - product.created_at) < timedelta(minutes=1)
        if product.sku not in made_up_skus or not made_with_the_link or await self._has_a_link(product_id):
            return
        try:
            async with self.db.begin_nested():
                await cascade_delete_product(self.db, product_id)
                await self.db.delete(product)
        except SQLAlchemyError as e:
            logger.warning("Product %s stays, a copy of a pushed product: %s", product_id, type(e).__name__)
        else:
            logger.info("Deleted product %s: a sync had made it of an item that a push created", product_id)

    async def _has_a_link(self, product_id: UUID) -> bool:
        stmt = select(ProductIntegrationLink.id).where(ProductIntegrationLink.product_id == product_id).limit(1)
        return (await self.db.execute(stmt)).first() is not None

    async def _link_of_item(
        self, integration_id: UUID, external_product_id: str, external_variant_id: str | None
    ) -> ProductIntegrationLink | None:
        """
        The link of this store item, whichever product it belongs to, as the database has it now. The
        older links of items without variants have the item's own id as their variant.
        """
        variant = ProductIntegrationLink.external_variant_id
        without_variants = variant.is_(None) | (variant == external_product_id)
        stmt = (
            select(ProductIntegrationLink)
            .where(
                ProductIntegrationLink.integration_id == integration_id,
                ProductIntegrationLink.external_product_id == external_product_id,
                (variant == external_variant_id) if external_variant_id else without_variants,
            )
            .execution_options(populate_existing=True)
        )
        return (await self.db.execute(stmt)).scalars().first()

    async def _get_links(self, product_id: UUID, integration_id: UUID) -> list[ProductIntegrationLink]:
        """Every link of this product to this store (one per variant), enabled or not, as the database has them now."""
        stmt = (
            select(ProductIntegrationLink)
            .where(
                ProductIntegrationLink.product_id == product_id,
                ProductIntegrationLink.integration_id == integration_id,
            )
            .execution_options(populate_existing=True)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def _get_user_integration(self, user_id: UUID, integration_id: UUID) -> Integration | None:
        """The user's integration with this id; None for an unknown id and for another user's alike."""
        stmt = select(Integration).where(
            Integration.id == integration_id,
            Integration.user_id == user_id,
        )
        result = await self.db.execute(stmt)
        return result.scalars().first()

    async def _products_not_linked_to(self, user_id: UUID, integrations: list[Integration]) -> list[Product]:
        """
        The user's products that at least one of these stores has no enabled link for,
        each once. Per store: a product linked to one store is still missing from another.
        """
        products: dict[UUID, Product] = {}
        for integration in integrations:
            linked_here = select(ProductIntegrationLink.product_id).where(
                ProductIntegrationLink.integration_id == integration.id,
                ProductIntegrationLink.sync_enabled,
            )
            stmt = select(Product).where(
                Product.user_id == user_id,
                Product.id.notin_(linked_here),
            )
            result = await self.db.execute(stmt)
            for product in result.scalars().all():
                products.setdefault(product.id, product)
        return list(products.values())

    @staticmethod
    def _already_linked(link: ProductIntegrationLink) -> dict[str, Any]:
        return {
            "success": True,
            "external_product_id": link.external_product_id,
            "external_variant_id": link.external_variant_id,
            "link_id": str(link.id),
            "message": "Product already linked",
            "action": "already_linked",
        }

    @staticmethod
    def _names_a_store_product(result: dict[str, Any]) -> bool:
        """
        Whether a push's result names a product the store now has, which a link has to point
        to: one created, or one a Shopify push left half made and could not delete again
        (SHOPIFY_PRODUCT_INCOMPLETE). That one is linked as well, and the push still
        reported as failed: unlinked, nothing would know of it, and the next push would put
        a second copy in the store.
        """
        return bool(result["success"]) or (
            result.get("error_code") == SHOPIFY_PRODUCT_INCOMPLETE and bool(result.get("external_product_id"))
        )

    @staticmethod
    def _pushed_price(product: Product, result: dict[str, Any]) -> float | None:
        """
        external_price of the link a push writes: the price the push gave the store product
        (the link column is a float). None when it did not get to set one: what the store
        charges is then not known.
        """
        if not result["success"] or not product.current_price:
            return None
        return float(product.current_price)

    async def _create_store_product(self, product: Product, integration: Integration) -> dict[str, Any]:
        """Create the product in the store; the platform push's result."""
        if integration.platform == EcommercePlatform.WOOCOMMERCE:
            return await self._push_to_woocommerce(product, integration)
        if integration.platform == EcommercePlatform.SHOPIFY:
            return await self._push_to_shopify(product, integration)
        return {
            "success": False,
            "error": f"Unsupported platform: {integration.platform.value}",
        }

    # ─── Disabled (stale) links ──────────────────────────────────

    async def _push_over_stale_links(
        self,
        product: Product,
        integration: Integration,
        stale_links: list[ProductIntegrationLink],
    ) -> dict[str, Any]:
        """
        Push a product whose links to this store are all disabled, without ever creating a
        second copy of a product the store still has.

        A link is disabled when a full sync did not see its product, or when a
        products/delete webhook came: the product may be gone, or the sync's fetch may
        have missed it. So the store is asked about each product the links point to:
          * it still has it: the links whose variant it still has are re-enabled, with the
            prices the store has just given for them, and nothing is created ("relinked");
          * it answers, for every one of them, that it has no such product: the product
            is pushed as a new store product and a stale link is replaced by the link to
            it ("replaced");
          * anything else (no clear answer; the product, but not the linked variant):
            nothing is created and nothing changes.
        """
        by_store_product: dict[str, list[ProductIntegrationLink]] = {}
        for link in stale_links:
            by_store_product.setdefault(link.external_product_id, []).append(link)

        # Each link to re-enable, with the store's answer about its product.
        to_relink: list[tuple[ProductIntegrationLink, ExternalProduct]] = []
        unclear = variant_missing = False
        for external_product_id, links in by_store_product.items():
            state, store_product = await self._store_product_state(integration, external_product_id)
            if state == STORE_HAS_PRODUCT:
                # Shopify lists the product's variants (its first 100); WooCommerce, none.
                variant_ids = {variant.id for variant in store_product.variants or []}
                kept = [
                    link
                    for link in links
                    if link.external_variant_id is None or not variant_ids or link.external_variant_id in variant_ids
                ]
                to_relink.extend((link, store_product) for link in kept)
                variant_missing = variant_missing or not kept
            elif state == STORE_ANSWER_UNCLEAR:
                unclear = True

        if to_relink:
            return await self._relink(to_relink)
        if variant_missing:
            logger.warning(
                f"Product {product.id}: integration {integration.id} still has the store product, "
                "but not the variant it was linked to; nothing created"
            )
            return {
                "success": False,
                "error": (
                    "The store still has this product, but not the variant it was linked to. "
                    "Nothing was created: link the product by hand."
                ),
                "error_code": "VARIANT_NOT_FOUND",
            }
        if unclear:
            return {
                "success": False,
                "error": "Could not check whether the store still has this product. Nothing was created: try again later.",
                "error_code": "STORE_CHECK_FAILED",
            }
        return await self._replace_stale_link(product, integration, stale_links[0])

    async def _relink(self, links: list[tuple[ProductIntegrationLink, ExternalProduct]]) -> dict[str, Any]:
        """
        Re-enable links to a product the store still has; each comes with the store's
        answer about its product (_store_product_state). Nothing is sent to the store.

        A link takes the prices that answer gives for what it points to (_store_prices),
        as the pull sync stores them, and last_price_pull_at moves with them: the link used
        to keep the price from before it was disabled, said to be read just now. When the
        answer gives no price for it, both stay as they were.
        """
        now = datetime.now(UTC)
        for link, store_product in links:
            link.sync_enabled = True
            prices = self._store_prices(link, store_product)
            if prices is not None:
                link.external_price, link.external_compare_at_price = prices
                # When the store's price was last read for this link: the model has no
                # last_synced_at (the sync-status route shows this one).
                link.last_price_pull_at = now
            link.updated_at = now
            self.db.add(link)
        await self.db.commit()

        first = links[0][0]
        logger.info(
            f"Re-enabled {len(links)} link(s) of product {first.product_id} to integration "
            f"{first.integration_id}: the store still has product {first.external_product_id}"
        )
        return {
            "success": True,
            "external_product_id": first.external_product_id,
            "external_variant_id": first.external_variant_id,
            "link_id": str(first.id),
            "message": "The store still has this product: link re-enabled",
            "action": "relinked",
        }

    @staticmethod
    def _store_prices(
        link: ProductIntegrationLink,
        store_product: ExternalProduct,
    ) -> tuple[float, float | None] | None:
        """
        (price, compare-at price) the store's answer gives for what this link points to, or
        None when it gives none. A link to a variant takes that variant's: Shopify's answer
        lists the product's variants, WooCommerce's names its variations by id only, and the
        product's own price is not a variation's. A link without a variant takes the
        product's (on Shopify, its first variant's), as the pull sync stores them. Floats,
        as the parsers give them and the link columns hold them.
        """
        if link.external_variant_id is not None:
            variant = next((v for v in store_product.variants or [] if v.id == link.external_variant_id), None)
            if variant is None or variant.price is None:
                return None
            return variant.price, variant.compare_at_price
        if store_product.price is None:
            return None
        return store_product.price, store_product.compare_at_price

    async def _replace_stale_link(
        self,
        product: Product,
        integration: Integration,
        link: ProductIntegrationLink,
    ) -> dict[str, Any]:
        """
        Push the product again (the store has no product for its links) and point the stale
        link at it. Also at a product the push left half made (_names_a_store_product); the
        result then stays a failure.
        """
        # Imported here: see _wait_for_other_pushes.
        from sqlalchemy.exc import IntegrityError

        result = await self._create_store_product(product, integration)
        if not self._names_a_store_product(result):
            return result

        stale_external_id = link.external_product_id
        now = datetime.now(UTC)
        try:
            async with self.db.begin_nested():
                link.external_product_id = result["external_product_id"]
                link.external_variant_id = result.get("external_variant_id")
                link.external_price = self._pushed_price(product, result)
                # Both described the store product that is gone.
                link.external_compare_at_price = None
                link.last_price_push_at = None
                link.last_price_pull_at = now
                link.sync_enabled = True
                link.updated_at = now
        except IntegrityError:
            # The store's webhook has linked the new item already: that link is used, and this one stays off.
            link = await self._create_integration_link(
                product_id=product.id,
                integration_id=integration.id,
                external_product_id=result["external_product_id"],
                external_variant_id=result.get("external_variant_id"),
                external_price=self._pushed_price(product, result),
            )
        await self.db.commit()

        result["link_id"] = str(link.id)
        if not result["success"]:
            return result  # linked, and still reported as failed (SHOPIFY_PRODUCT_INCOMPLETE)
        result["action"] = "replaced"
        logger.info(
            f"Pushed product {product.id} to {integration.platform.value} again: the store had no product "
            f"{stale_external_id}; link {link.id} now points to {result['external_product_id']}"
        )
        return result

    async def _store_product_state(
        self,
        integration: Integration,
        external_product_id: str,
    ) -> tuple[str, ExternalProduct | None]:
        """
        Whether the store still has this product: (STORE_HAS_PRODUCT, the product),
        (STORE_LACKS_PRODUCT, None) or (STORE_ANSWER_UNCLEAR, None).

        The platform's own single-product fetch decides "present". It returns None both
        for a product the store does not have and for every failure (timeout, refused
        token, 5xx, throttling, a GraphQL error), so None alone never makes a product
        "gone": the store has to say so outright (_store_says_product_is_gone).

        CredentialsInvalidError when the store's saved credentials cannot be read or renewed:
        no later try would get an answer (push_product_to_store handles it).
        """
        try:
            access_token = await get_access_token(
                self.db, integration, decrypt=credential_reader(integration, decrypt_token)
            )
        except CredentialsInvalidError:
            raise
        except Exception as e:
            logger.warning("No access token now for the store of integration %s (%s)", integration.id, type(e).__name__)
            return STORE_ANSWER_UNCLEAR, None
        try:
            store_product = await self._platform_service(integration.platform).fetch_single_product(
                store_url=integration.store_url,
                access_token=access_token,
                external_product_id=external_product_id,
            )
            if store_product is not None:
                return STORE_HAS_PRODUCT, store_product
            if await self._store_says_product_is_gone(integration, access_token, external_product_id):
                return STORE_LACKS_PRODUCT, None
            logger.warning(
                f"Integration {integration.id}: no clear answer whether the store still has product "
                f"{external_product_id}; nothing created"
            )
        except Exception as e:
            # The class (and HTTP status) only: the text can carry what the store answered.
            status_code = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
            logger.warning(
                "Could not check product %s in the store of integration %s: %s %s",
                external_product_id,
                integration.id,
                type(e).__name__,
                status_code or "",
            )
        return STORE_ANSWER_UNCLEAR, None

    @staticmethod
    def _platform_service(platform: EcommercePlatform) -> "EcommerceService":
        # Imported here like RetryableClient in the pushes: these modules need core.* at import.
        if platform == EcommercePlatform.SHOPIFY:
            from services.integration.shopify_service import ShopifyService

            return ShopifyService()
        if platform == EcommercePlatform.WOOCOMMERCE:
            from services.integration.woocommerce_service import WooCommerceService

            return WooCommerceService()
        raise ValueError(f"Unsupported platform: {platform}")

    async def _store_says_product_is_gone(
        self,
        integration: Integration,
        access_token: str,
        external_product_id: str,
    ) -> bool:
        """True only when the store answers outright that it has no product with this id."""
        if not (external_product_id.isascii() and external_product_id.isdigit()):
            return False  # product ids are numbers on both platforms: this one is never "gone"
        if integration.platform == EcommercePlatform.SHOPIFY:
            return await self._shopify_says_product_is_gone(integration, access_token, external_product_id)
        if integration.platform == EcommercePlatform.WOOCOMMERCE:
            return await self._woocommerce_says_product_is_gone(integration, access_token, external_product_id)
        return False

    async def _shopify_says_product_is_gone(
        self,
        integration: Integration,
        access_token: str,
        external_product_id: str,
    ) -> bool:
        """
        Shopify's `product(id:)` is null for an id the shop does not have. An error
        (access denied, throttled) comes in `errors`, sometimes next to a null product:
        that is no answer (ShopifyService._graphql() raises for it, and so does it for an
        answer that is not JSON; _store_product_state takes any exception for no answer).

        Sent through ShopifyService._graphql(), like the fetch this answer completes: the
        same URL, API version and shop-host check, and the warning for an answer served by
        another API version (BUG-463).
        """
        from services.integration.http_client import RetryableClient

        shopify = self._shopify_service()
        shop_domain = shopify._get_shop_domain(integration.store_url)
        async with RetryableClient(integration.store_url, "shopify", timeout=30.0) as client:
            data = await shopify._graphql(
                client,
                shop_domain,
                access_token,
                _SHOPIFY_PRODUCT_STILL_IN_STORE,
                {"id": shopify._gid("Product", external_product_id)},
            )
        return _says_no_such_product(data)

    async def _woocommerce_says_product_is_gone(
        self,
        integration: Integration,
        access_token: str,
        external_product_id: str,
    ) -> bool:
        """
        Only WooCommerce's own answer for an id it does not have counts: 404 with the code
        woocommerce_rest_product_invalid_id. A 404 from anything else (no REST API at that
        address, a proxy's error page) is no answer; a product in the trash is still there
        (200). The request leaves the circuit breaker out: the 404 it expects is the store
        working, and fetch_single_product has already counted it as a failure once.
        """
        from services.integration.http_client import RetryableClient
        from services.integration.woocommerce_service import WooCommerceService, parse_credentials

        woocommerce = WooCommerceService()
        consumer_key, consumer_secret = parse_credentials(access_token)
        base_url = woocommerce.normalize_store_url(integration.store_url)
        url = f"{base_url}/wp-json/{woocommerce.API_VERSION}/products/{external_product_id}"
        try:
            async with RetryableClient(
                integration.store_url,
                "woocommerce",
                woocommerce.retry_config,
                timeout=15.0,
                use_circuit_breaker=False,
            ) as client:
                await client.get(url, auth=(consumer_key, consumer_secret))
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 404:
                raise
            try:
                body = e.response.json()
            except ValueError:
                return False  # not WooCommerce's answer
            return isinstance(body, dict) and body.get("code") == WOOCOMMERCE_NO_SUCH_PRODUCT
        return False  # the store answered with the product

    async def sync_product_on_create(self, product: Product, user_id: UUID, auto_push: bool = True) -> dict[str, Any]:
        """Auto-push product to all active integrations on creation."""
        if not auto_push:
            return {"synced": False, "reason": "auto_push disabled"}

        integrations = await self.get_all_user_integrations(user_id)
        if not integrations:
            return {"synced": False, "reason": "no_active_integrations"}

        results = []
        for integration in integrations:
            result = await self.push_product_to_store(product, integration)
            results.append(
                {
                    "integration_id": str(integration.id),
                    "platform": integration.platform.value,
                    "store_url": integration.store_url,
                    **result,
                }
            )

        return {
            "synced": True,
            "integrations_count": len(integrations),
            "results": results,
        }

    async def link_existing_product(
        self,
        product_id: UUID,
        integration_id: UUID,
        external_product_id: str,
        external_variant_id: str | None = None,
    ) -> dict[str, Any]:
        """Manually link an SSP product to an external product/variant the store has (look_up_store_item).

        Refused when the item is linked to another product (BUG-841): a second link would give the item
        two products, and each price push of the one would overwrite the other's price in the store.

        FIX: Passes external_variant_id to _get_existing_link so it won't
        accidentally overwrite a different variant's link.
        """
        # Imported here: see _wait_for_other_pushes.
        from sqlalchemy.exc import IntegrityError

        stmt = select(Product).where(Product.id == product_id)
        result = await self.db.execute(stmt)
        product = result.scalars().first()
        if not product:
            return {"success": False, "error": "Product not found"}

        stmt = select(Integration).where(Integration.id == integration_id)
        result = await self.db.execute(stmt)
        integration = result.scalars().first()
        if not integration:
            return {"success": False, "error": "Integration not found"}

        in_the_store = await self.look_up_store_item(product, integration, external_product_id, external_variant_id)

        # An item without variants: its own id stands for one in older links.
        variant_id = external_variant_id or None
        if variant_id == external_product_id:
            variant_id = None
        item = (integration_id, external_product_id, variant_id)
        existing = await self._link_of_item(*item)
        already_linked = {"success": False, "error": "This external product variant is already linked"}
        if existing and existing.product_id != product_id:
            return already_linked
        # FIX: Pass variant_id to avoid overwriting a different variant's link
        existing = existing or await self._get_existing_link(
            product_id, integration_id, external_variant_id=external_variant_id
        )
        link = existing or ProductIntegrationLink(product_id=product_id, integration_id=integration_id)
        now = datetime.now(UTC)
        try:
            async with self.db.begin_nested():
                if existing is None or existing.external_product_id != external_product_id:
                    link.last_price_push_at = None  # that push was to another item
                link.external_product_id = external_product_id
                link.external_variant_id = variant_id
                link.external_price = in_the_store.price
                link.external_compare_at_price = in_the_store.compare_at_price
                link.sync_enabled = True
                link.last_price_pull_at = now
                link.updated_at = now
                self.db.add(link)
        except IntegrityError:
            if await self._link_of_item(*item) is None:
                raise  # it was not the item: the product or the store is gone
            return already_linked  # by another request, at this moment
        await self.db.commit()
        return {
            "success": True,
            "link_id": str(link.id),
            "message": "Updated existing link" if existing else "Created new link",
        }

    async def look_up_store_item(
        self,
        product: Product,
        integration: Integration,
        external_product_id: str,
        external_variant_id: str | None = None,
    ) -> ExternalProduct | ExternalProductVariant:
        """
        Ask the store for the item that `product` is to be linked to by hand: what holds the item's
        price there, the variant when one is named. A sync takes the ids from the store; these
        come with the request, and every later price goes to what they name.

        ItemNotLinkedError when the store does not have the item or cannot be asked. Ends the
        transaction, so that no connection is held while the store answers, and reads the product
        and the store again afterwards.
        """
        if integration.status not in (IntegrationStatus.ACTIVE, IntegrationStatus.ERROR):
            raise ItemNotLinkedError(400, STORE_NOT_CONNECTED)
        if not _STORE_ID.fullmatch(external_product_id):
            raise ItemNotLinkedError(404, NO_SUCH_STORE_PRODUCT)

        await self.db.commit()
        try:
            item = await self._ask_for_item(integration, external_product_id, external_variant_id)
        except CredentialsInvalidError:
            logger.error("Link to integration %s: its saved credentials cannot be used", integration.id)
            await record_reconnect_required(self.db, integration)
            await self.db.commit()
            raise ItemNotLinkedError(400, CREDENTIALS_UNREADABLE) from None

        gone = await self._gone_meanwhile(product, integration)
        if gone and gone["error_code"] == "INTEGRATION_NOT_ACTIVE":
            raise ItemNotLinkedError(400, STORE_NOT_CONNECTED)
        if gone:
            raise ItemNotLinkedError(404, gone["error"])
        return item

    async def _ask_for_item(
        self, integration: Integration, external_product_id: str, external_variant_id: str | None
    ) -> ExternalProduct | ExternalProductVariant:
        """look_up_store_item's question to the store. CredentialsInvalidError: see _store_product_state."""
        state, store_product = await self._store_product_state(integration, external_product_id)
        if state == STORE_LACKS_PRODUCT:
            raise ItemNotLinkedError(404, NO_SUCH_STORE_PRODUCT)
        if store_product is None:
            raise ItemNotLinkedError(503, STORE_NOT_ASKED)
        if external_variant_id in (None, "", external_product_id):  # (X, X): see unlinked_items.store_item
            return store_product
        if integration.platform == EcommercePlatform.WOOCOMMERCE:
            return await self._woocommerce_variation(integration, external_product_id, external_variant_id)
        for variant in store_product.variants or []:
            if variant.id == external_variant_id:
                return variant
        if store_product.variants_complete:
            raise ItemNotLinkedError(404, NO_SUCH_STORE_VARIANT)
        raise ItemNotLinkedError(503, STORE_NOT_ASKED)

    async def _woocommerce_variation(
        self, integration: Integration, external_product_id: str, variation_id: str
    ) -> ExternalProduct:
        """A variation, at its own address: its product names it by id only."""
        if not _STORE_ID.fullmatch(variation_id):
            raise ItemNotLinkedError(404, NO_SUCH_STORE_VARIANT)
        access_token = await get_access_token(
            self.db, integration, decrypt=credential_reader(integration, decrypt_token)
        )
        try:
            variation = await self._platform_service(EcommercePlatform.WOOCOMMERCE).fetch_single_product(
                store_url=integration.store_url,
                access_token=access_token,
                external_product_id=f"{external_product_id}/variations/{variation_id}",
                raise_on_failure=True,
            )
        except Exception as e:
            logger.warning(
                "Could not check a variation of product %s in the store of integration %s: %s",
                external_product_id,
                integration.id,
                type(e).__name__,
            )
            raise ItemNotLinkedError(503, STORE_NOT_ASKED) from None
        if variation is None:
            raise ItemNotLinkedError(404, NO_SUCH_STORE_VARIANT)
        return variation

    async def bulk_push_products(
        self,
        user_id: UUID,
        product_ids: list[UUID] | None = None,
        integration_id: UUID | None = None,
    ) -> dict[str, Any]:
        """
        Push products to the user's stores: the one integration_id names (it has to be
        the user's and active; otherwise the result is an error with error_code
        INTEGRATION_NOT_FOUND or INTEGRATION_NOT_ACTIVE and nothing is pushed), or
        every active integration.

        Without product_ids: every product of the user that one of those stores has no
        enabled link for (see push_product_to_store for what a disabled link gets).

        Counted per product and store: pushed (now linked by this call: created in the
        store, or relinked to the product the store still has), relinked (how many of
        those were relinks), skipped (already linked) and failed.
        """
        if integration_id is not None:
            integration = await self._get_user_integration(user_id, integration_id)
            if integration is None:
                return {"success": False, "error": "Integration not found", "error_code": "INTEGRATION_NOT_FOUND"}
            if integration.status != IntegrationStatus.ACTIVE:
                return {"success": False, "error": "Integration is not active", "error_code": "INTEGRATION_NOT_ACTIVE"}
            integrations = [integration]
        else:
            integrations = await self.get_all_user_integrations(user_id)
            if not integrations:
                return {"success": False, "error": "No active integrations"}

        if product_ids:
            stmt = select(Product).where(
                Product.id.in_(product_ids),
                Product.user_id == user_id,
            )
            result = await self.db.execute(stmt)
            products = list(result.scalars().all())
        else:
            products = await self._products_not_linked_to(user_id, integrations)

        if not products:
            return {"success": True, "message": "No products to push", "pushed": 0}

        results: dict[str, Any] = {
            "total_products": len(products),
            "total_integrations": len(integrations),
            "pushed": 0,
            "relinked": 0,
            "skipped": 0,
            "failed": 0,
            "details": [],
        }

        for product in products:
            for integration in integrations:
                push_result = await self.push_product_to_store(product, integration)
                action = push_result.get("action")
                if not push_result["success"]:
                    results["failed"] += 1
                elif action == "already_linked":
                    results["skipped"] += 1
                else:
                    results["pushed"] += 1
                    if action == "relinked":
                        results["relinked"] += 1
                results["details"].append(
                    {
                        "product_id": str(product.id),
                        "product_name": product.name,
                        "integration_id": str(integration.id),
                        "platform": integration.platform.value,
                        **push_result,
                    }
                )

        return results
