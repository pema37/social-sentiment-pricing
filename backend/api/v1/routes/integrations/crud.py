# backend/api/v1/routes/integrations/crud.py
"""
Integration CRUD endpoints.

FIX (2026-01-24): The DELETE endpoint now performs a HARD DELETE when the
integration is already disconnected. Previously it only did a soft delete
(changing status to DISCONNECTED), so clicking "Delete" on a disconnected
integration did nothing visible - the record remained in the database and UI.

FIX (2026-01-27): Also delete IntegrationSyncLog records before deleting
the integration to avoid foreign key constraint violations.

FIX (2026-01-27): PATCH now supports credential updates for WooCommerce
(consumer_key + consumer_secret) to allow reconnection without deleting.

FIX (2026-03-29): Moved UUID import out of TYPE_CHECKING block so FastAPI
can resolve path parameter annotations at runtime (from __future__ import
annotations turns all annotations into strings).

FIX (2026-11-30): The hard delete deleted nothing. `db` is an AsyncSession and
AsyncSession.delete() is a coroutine function: BUGS.md BUG-038 had removed the three
`await`s ("Session.delete() is synchronous"), after which each call only created a
coroutine that was never run, the commit had nothing to delete, and the route still
answered 204. The awaits are back; tests/integration_security/test_async_deletes.py
runs the route against a real AsyncSession.

Now:
- Active/Paused integrations → Soft delete (status = DISCONNECTED)
- Already Disconnected integrations → Hard delete (removed from database)
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlmodel import select

from core.deps import get_current_user
from core.encryption import encrypt_token
from core.rate_limit import WRITE_RATE_LIMIT, rate_limit
from db.session import get_session
from models.integration import (
    EcommercePlatform,
    Integration,
    IntegrationStatus,
    IntegrationSyncLog,
    ProductIntegrationLink,
)
from schemas.integration import (
    IntegrationListResponse,
    IntegrationResponse,
    IntegrationUpdate,
)
from services.integration import WebhookRegistrationService, WooCommerceService
from services.integration.account_closing import account_is_open
from services.integration.replaced_products import REPLACING_PRODUCTS_SETTING
from services.integration.shopify_billing import _PENDING_SETTINGS
from services.integration.store_currency import STORE_CURRENCY_SETTING
from services.integration.unlinked_items import UNLINKED_ITEMS_SETTING
from services.integration.woocommerce_service import ERROR_KEYS_CANNOT_WRITE

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from models.user import User

logger = logging.getLogger(__name__)

router = APIRouter()

# What the app itself notes in an integration's settings.
_APP_SETTINGS = {UNLINKED_ITEMS_SETTING, REPLACING_PRODUCTS_SETTING, STORE_CURRENCY_SETTING, *_PENDING_SETTINGS}


@router.get("/", response_model=IntegrationListResponse)
async def list_integrations(
    request: Request,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> IntegrationListResponse:
    """List all integrations for current user."""
    stmt = select(Integration).where(Integration.user_id == current_user.id)

    result = await db.execute(stmt)
    integrations_list = list(result.scalars().all())

    # Sort in Python to avoid SQLAlchemy type issues with .desc()
    integrations_sorted = sorted(
        integrations_list, key=lambda x: x.created_at if x.created_at else datetime.min, reverse=True
    )

    return IntegrationListResponse(
        integrations=[IntegrationResponse.model_validate(i) for i in integrations_sorted],
        total=len(integrations_sorted),
    )


@router.get("/{integration_id}", response_model=IntegrationResponse)
async def get_integration(
    request: Request,
    integration_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> IntegrationResponse:
    """Get a specific integration."""
    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    return IntegrationResponse.model_validate(integration)


@router.patch("/{integration_id}", response_model=IntegrationResponse)
@rate_limit(WRITE_RATE_LIMIT)
async def update_integration(
    request: Request,
    integration_id: UUID,
    data: IntegrationUpdate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> IntegrationResponse:
    """
    Update integration settings.

    FIX (2026-01-27): Now supports credential updates for WooCommerce.
    If consumer_key and consumer_secret are provided, will:
    1. Verify the new credentials against the store
    2. Update the encrypted credentials
    3. Clear any error messages
    4. Set status to ACTIVE, unless the integration is PAUSED: only the merchant ends a
       pause, through `status` (in this request or a later one). New keys end an error or
       a disconnection, never a pause (BUG-821's rule, the WooCommerce half).

    CHANGED 2026-12-23 (BUG-816): `status` alone does not take an integration out of
    DISCONNECTED (409). It would count as linked to its shop again, and be given the
    shop's next token, although nobody connected the store.

    CHANGED 2026-12-23 (BUG-822): the request is applied to the integration as it is once
    the store has answered, not as it was before. A pause set meanwhile stays, and a
    disconnection too: new keys connect a store that was disconnected when they were sent,
    not one disconnected since (409). Nothing of a refused request is stored.

    CHANGED 2026-12-24 (BUG-661): `settings` replaces what a client stored there. What the app
    notes in them (_APP_SETTINGS) stays as it is.

    An integration that became ACTIVE, or got new keys and is ACTIVE, has its webhooks
    registered (BUG-640), best effort: the store may have none, for a paused store that is
    connected again gets none, or have disabled them while it was refused.
    """
    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    was_disconnected = integration.status == IntegrationStatus.DISCONNECTED
    credentials = None

    # ═══════════════════════════════════════════════════════════════════════════
    # FIX (2026-01-27): Handle WooCommerce credential updates
    # ═══════════════════════════════════════════════════════════════════════════
    if data.consumer_key and data.consumer_secret:
        # Only WooCommerce supports API key updates
        if integration.platform != EcommercePlatform.WOOCOMMERCE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Credential updates are only supported for WooCommerce integrations",
            )

        # Verify new credentials before saving
        credentials = f"{data.consumer_key}:{data.consumer_secret}"
        service = WooCommerceService()

        await db.commit()  # the connection goes back to the pool while the store answers (BUG-726)
        is_valid = await service.verify_credentials(
            store_url=integration.store_url,
            access_token=credentials,
        )

        if not is_valid:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid API credentials. Please verify your consumer key and secret.",
            )
        if not await service.may_write(integration.store_url, credentials):  # BUG-1120
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=ERROR_KEYS_CANNOT_WRITE)

        # The account can have been closed while the store checked the keys: its stores stay disconnected
        if not await account_is_open(db, current_user.id):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Inactive user")

    # Read again: the store may have taken its time (BUG-822). Every column is loaded anew, so
    # that SQLAlchemy compares what is set below with what is stored now, and nothing else can
    # change the row before the commit. The lock is the one an UPDATE takes: FOR UPDATE would
    # also wait for the links a running sync inserts for this store.
    result = await db.execute(stmt.with_for_update(key_share=True).execution_options(populate_existing=True))
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    asked_status = IntegrationStatus(data.status.value) if data.status is not None else integration.status
    if integration.status == IntegrationStatus.DISCONNECTED:
        connected_by_keys = credentials is not None and was_disconnected
        if not connected_by_keys and (credentials is not None or asked_status != integration.status):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This store is disconnected. Connect it again to use it.",
            )

    register_webhooks = credentials is not None or integration.status != IntegrationStatus.ACTIVE

    # Handle basic field updates
    if data.store_name is not None:
        integration.store_name = data.store_name
    integration.status = asked_status
    if data.settings is not None:
        # The app's own notes are kept there too: a client neither drops nor writes them.
        integration.settings = {
            **{key: value for key, value in data.settings.items() if key not in _APP_SETTINGS},
            **{key: value for key, value in (integration.settings or {}).items() if key in _APP_SETTINGS},
        }

    if credentials is not None:
        # Credentials are valid - update them
        integration.access_token_encrypted = encrypt_token(credentials)
        integration.error_message = None  # Clear old errors
        # Not a PAUSED one: that is the merchant's, set through `status` above (this request
        # may have asked for it together with the keys). The paused store's syncs and price
        # pushes must not start again because its keys changed.
        if integration.status != IntegrationStatus.PAUSED:
            integration.status = IntegrationStatus.ACTIVE

        logger.info(f"WooCommerce credentials updated for integration {integration_id}")

    integration.updated_at = datetime.now(UTC)
    db.add(integration)
    await db.commit()
    await db.refresh(integration)

    if register_webhooks:
        await WebhookRegistrationService(db).register_if_active(integration)

    return IntegrationResponse.model_validate(integration)


@router.delete("/{integration_id}", status_code=status.HTTP_204_NO_CONTENT)
@rate_limit(WRITE_RATE_LIMIT)
async def disconnect_integration(
    request: Request,
    integration_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
) -> None:
    """
    Disconnect or delete an integration.

    Behavior:
    - ACTIVE/PAUSED integrations: Soft delete (status → DISCONNECTED)
      - Unregisters webhooks from the platform
      - Keeps the record for potential reconnection

    - DISCONNECTED integrations: Hard delete (removed from database)
      - Deletes all associated sync logs
      - Deletes all associated product links
      - Permanently removes the integration record

    FIX (2026-01-24): Previously this only did soft delete, so clicking "Delete"
    on an already-disconnected integration did nothing. Now it actually removes it.

    FIX (2026-01-27): Now also deletes IntegrationSyncLog records to avoid
    foreign key constraint violations.
    """
    stmt = select(Integration).where(
        Integration.id == integration_id,
        Integration.user_id == current_user.id,
    )
    result = await db.execute(stmt)
    integration = result.scalars().first()

    if not integration:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Integration not found")

    # ═══════════════════════════════════════════════════════════════════════════
    # FIX: If already disconnected, perform HARD DELETE
    # ═══════════════════════════════════════════════════════════════════════════
    if integration.status == IntegrationStatus.DISCONNECTED:
        # FIX (2026-01-27): Delete sync logs first (foreign key constraint)
        sync_logs_stmt = select(IntegrationSyncLog).where(IntegrationSyncLog.integration_id == integration_id)
        sync_logs_result = await db.execute(sync_logs_stmt)
        sync_logs = list(sync_logs_result.scalars().all())

        # AsyncSession.delete() is a coroutine: without `await` nothing is deleted.
        for log in sync_logs:
            await db.delete(log)

        # Delete associated product links (foreign key constraint)
        links_stmt = select(ProductIntegrationLink).where(ProductIntegrationLink.integration_id == integration_id)
        links_result = await db.execute(links_stmt)
        links = list(links_result.scalars().all())

        for link in links:
            await db.delete(link)

        # Now delete the integration itself
        await db.delete(integration)
        await db.commit()

        logger.info(
            f"Integration {integration_id} permanently deleted by user {current_user.id} "
            f"(removed {len(sync_logs)} sync logs, {len(links)} product links)"
        )
        return

    # ═══════════════════════════════════════════════════════════════════════════
    # ACTIVE/PAUSED: Soft delete - unregister webhooks and mark as disconnected
    # ═══════════════════════════════════════════════════════════════════════════
    if integration.status in (IntegrationStatus.ACTIVE, IntegrationStatus.PAUSED, IntegrationStatus.ERROR):
        try:
            webhook_service = WebhookRegistrationService(db)
            await webhook_service.unregister_webhooks(integration.id)
            logger.info(f"Webhooks unregistered for integration {integration_id}")
        except Exception as e:
            # The type only: the text can carry the store's answer or SQL.
            logger.warning("Failed to unregister webhooks of integration %s: %s", integration_id, type(e).__name__)

    integration.status = IntegrationStatus.DISCONNECTED
    integration.updated_at = datetime.now(UTC)
    db.add(integration)
    await db.commit()

    logger.info(f"Integration {integration_id} disconnected by user {current_user.id}")
