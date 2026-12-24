"""
Which ActualPrice account a Shopify shop is linked to.

FIX (2026-12-15, review F1): sign-in from inside the Shopify admin. A verified Shopify ID
token (shopify_session_token.py) names a shop, not an ActualPrice account, and accounts
are not made per shop: a merchant registers, then connects a shop. So the account a shop's
embedded session belongs to is looked up from the shop's integrations. This module is that
lookup, and it writes nothing.

An integration LINKS a shop to its owner when all three hold (shopify_auth.links_its_shop):

  * it has an owner (user_id);
  * it holds an access token (shopify_auth.holds_token). An integration gets a token only
    from a completed code exchange, or from the claim of an integration such an exchange
    made: both are decided by the browser that completed OAuth with Shopify for the shop.
    An integration without one shows only that somebody typed the shop's name
    (POST /oauth/init stores it with a placeholder), which anyone signed in can do; and
    after an uninstall the token is the placeholder again;
  * its status is not DISCONNECTED: the link was taken away. That is the owner's word and
    nothing more: DELETE and PATCH /integrations/{id} let an owner set the status (since
    2026-12-23 PATCH does not take a disconnection back: 409, BUG-816), and closing the
    account sets it (BUG-812).

FIX (2026-12-23, BUG-902): several accounts can link one shop, and until then that was
always ambiguous: an employee's old connection kept the merchant out of the embedded app.
Shopify keeps one current token pair per app and shop, and each completed code exchange
retires the pairs before it. So the shop belongs to the account whose link holds the newest
pair: no integration of another account may hold one as new (shopify_auth.holds_newer_pair).
The status of that other integration does not matter, because an account that connected the
shop last and then disconnected it still holds the newest pair. Integrations nobody owns
never count: they wait for a claim. By the same rule, with the same functions, the OAuth
callback gives an account's integration the shop's new token without that account's session
(api/v1/routes/integrations/oauth.py, _may_have_the_token_without_a_session). The two must
decide alike: tests/integration_security/test_r3b_embedded_b_callback_alike.py compares them.

Pairs are ordered by token_expires_at, the expiry of the access token. That is the order in
which Shopify issued them only while every pair has the same lifetime (expires_in, an hour
today). No route lets an owner write it. A token without an expiry (a non-expiring offline
token) is older than any pair that has one; two such tokens cannot be ordered.

The answer (ShopLink):

  * linked: the account whose link holds the newest pair, with the integration of that
    account to name (the ACTIVE one, else the most recently updated) and whether it has to
    be reconnected (status ERROR: the store refused the stored token);
  * ambiguous: no pair is newer than a link's, but an integration of another account holds
    one that is equally new or cannot be ordered with it. No account is picked: each of them
    completed OAuth for the shop, an account can hold other stores, and whoever opens the
    app in the shop's admin would act as the picked account. Connecting the shop again in
    one of the accounts settles it at once, and so does deleting it in the others once it is
    disconnected there. Disconnecting alone does not: a disconnected integration keeps its
    token, which may be the later one, until the link that is left gets a newer pair (from
    token_manager.migrate_integration_token for a token without an expiry, else from its
    next refresh);
  * not linked: anything else. No integration links the shop, or the account that connected
    it last has disconnected it and the links that are left hold older pairs.

When it is linked or not linked, claim_integration_id is the integration of the shop that
nobody owns and that holds a token, if there is one: what the OAuth callback keeps when it
may give the token to no account (api/v1/routes/integrations/oauth.py), to be claimed with
POST /integrations/{id}/claim.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.integration import IntegrationStatus
from models.user import User
from services.integration.shop_integrations import shopify_integrations_of_shop
from services.integration.shopify_auth import holds_newer_pair, holds_token, links_its_shop

_EARLIEST = datetime.min.replace(tzinfo=UTC)


class ShopLinkState(StrEnum):
    LINKED = "linked"
    NOT_LINKED = "not_linked"
    AMBIGUOUS = "ambiguous"


@dataclass(frozen=True)
class ShopLink:
    """What ShopifySessionService.link_for_shop answers (see the module docstring)."""

    state: ShopLinkState
    # LINKED only: the account (not shown by repr(): a User prints all its fields), and the
    # integration of the shop to name.
    user: User | None = field(default=None, repr=False)
    integration_id: UUID | None = None
    integration_status: IntegrationStatus | None = None
    needs_reconnect: bool = False
    # LINKED and NOT_LINKED: an integration of the shop that waits for a claim, if any.
    claim_integration_id: UUID | None = None
    # AMBIGUOUS only: the integrations it cannot decide between, for the log.
    linking_integration_ids: tuple[UUID, ...] = ()


def _moment(value: Any) -> datetime:
    """A stored timestamp as an aware datetime (the earliest one for a missing value)."""
    if not isinstance(value, datetime):
        return _EARLIEST
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _recency(row: Any) -> tuple[datetime, datetime, str]:
    """Sorts the most recently updated last; the id settles a tie the same way every time."""
    created = _moment(row.created_at)
    updated = _moment(row.updated_at) if isinstance(row.updated_at, datetime) else created
    return updated, created, str(row.id)


class ShopifySessionService:
    """Reads which account a shop is linked to. Never writes, never commits."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def link_for_shop(self, shop: str) -> ShopLink:
        """
        The link of `shop`, a lower-case `<name>.myshopify.com` host as a verified ID token
        gives it (see the module docstring). Any other value is no shop: not linked, and
        nothing is read.
        """
        rows = await shopify_integrations_of_shop(self.session, shop)
        links = [row for row in rows if links_its_shop(row)]
        owned = [row for row in rows if row.user_id is not None and holds_token(row)]
        waiting = [row for row in rows if row.user_id is None and holds_token(row)]
        claim_integration_id = max(waiting, key=_recency).id if waiting else None

        # For each link, the integrations of other accounts whose pair is not known to be older than its own.
        rivals = {
            link.id: [row for row in owned if row.user_id != link.user_id and not holds_newer_pair(link, row)]
            for link in links
        }
        owners = {link.user_id for link in links if not rivals[link.id]}
        if not owners:
            undecided = [link for link in links if not any(holds_newer_pair(row, link) for row in rivals[link.id])]
            if undecided:
                in_question = {row.id: row for link in undecided for row in (link, *rivals[link.id])}
                return ShopLink(
                    state=ShopLinkState.AMBIGUOUS,
                    linking_integration_ids=tuple(row.id for row in sorted(in_question.values(), key=_recency)),
                )
            return ShopLink(state=ShopLinkState.NOT_LINKED, claim_integration_id=claim_integration_id)

        (owner_id,) = owners  # one at most: of two pairs, only one can be the newer
        user = (await self.session.execute(select(User).where(User.id == owner_id))).scalars().first()
        if user is None:
            # The foreign key rules this out; a link to nobody is no link.
            return ShopLink(state=ShopLinkState.NOT_LINKED, claim_integration_id=claim_integration_id)

        chosen = max(
            (link for link in links if link.user_id == owner_id),
            key=lambda link: (link.status == IntegrationStatus.ACTIVE, *_recency(link)),
        )
        return ShopLink(
            state=ShopLinkState.LINKED,
            user=user,
            integration_id=chosen.id,
            integration_status=chosen.status,
            needs_reconnect=chosen.status == IntegrationStatus.ERROR,
            claim_integration_id=claim_integration_id,
        )
