# backend/services/integration/webhook_registration.py

"""
Webhook Registration Service

Manages webhook registration/unregistration for integrations.
Called when integrations are connected or disconnected.

FIXED (2026-12-23): BUG-640. A WooCommerce store signs its deliveries with a secret of the
webhook's own, and nothing here ever chose or stored one, so the webhook route refused every
delivery. The service makes one random secret per WooCommerce integration and stores it
encrypted (integrations.webhook_secret_encrypted) before the store hears of it.

CHANGED (2026-12-23): BUG-645. Every active store's webhooks are registered again once a day
(workers/tasks/webhook_tasks.py). So a run in which a topic failed keeps the ids stored
before, and one that ends after its merchant disconnected the store takes its webhooks back.

CHANGED (2026-12-24): BUG-012. A store whose token cannot be read, or whose renewal Shopify
refused, is set to ERROR here: its merchant can reconnect a store in ERROR, not an ACTIVE one.
"""

import logging
import secrets
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.config import settings
from core.encryption import decrypt_token, encrypt_token
from models.integration import EcommercePlatform, Integration, IntegrationStatus
from services.integration.exceptions import CredentialsInvalidError
from services.integration.token_manager import get_access_token

from .schemas import WebhookRegistration
from .shopify_service import ShopifyService
from .stored_credentials import credential_reader, record_reconnect_required
from .woocommerce_service import WooCommerceService

logger = logging.getLogger(__name__)


class IntegrationNotActiveError(ValueError):
    """Webhooks were asked for an integration that gets none: it is gone, or it is not ACTIVE."""


class WebhookRegistrationService:
    """
    Manages webhook lifecycle for integrations.

    - Registers webhooks when integration is connected
    - Unregisters webhooks when integration is disconnected
    - Stores webhook IDs for later cleanup
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self._shopify = ShopifyService()
        self._woocommerce = WooCommerceService()

    def _get_callback_url(self, platform: EcommercePlatform, integration_id: UUID) -> str:
        """
        Get the webhook callback URL for a platform: the integration's own route.

        For Shopify it receives the product topics only. The app topics (app/uninstalled,
        app_subscriptions/update) are registered at the billing webhook routes, whatever
        URL is passed (shopify_webhooks.webhook_callback_url); until 2026-12-01 they were
        sent here too, where nothing handled them. An app/uninstalled of such a registration
        is recorded there since 2026-12-23 (BUG-815).
        """
        base_url = settings.BACKEND_URL.rstrip("/")

        if platform == EcommercePlatform.SHOPIFY:
            return f"{base_url}/api/v1/webhooks/shopify/{integration_id}"
        elif platform == EcommercePlatform.WOOCOMMERCE:
            return f"{base_url}/api/v1/webhooks/woocommerce/{integration_id}"
        else:
            raise ValueError(f"Unsupported platform: {platform}")

    async def register_webhooks(
        self,
        integration_id: UUID,
    ) -> list[WebhookRegistration]:
        """
        Register webhooks for an integration.

        Called after successful OAuth/connection, and once a day. The store keeps one webhook per
        topic however often it is asked.

        Args:
            integration_id: The integration to register webhooks for

        Returns:
            List of WebhookRegistration results

        Raises:
            IntegrationNotActiveError: the integration is gone or not active, or its merchant
                disconnected it while the store was being asked
            CredentialsInvalidError: the stored token cannot be read, or Shopify refused to
                renew it: the merchant has to reconnect the store, which is not asked and is
                now in ERROR
            TokenRefreshUnavailableError: an expired Shopify token could not be renewed just now
        """
        # Get integration
        stmt = select(Integration).where(Integration.id == integration_id)
        result = await self.db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            raise IntegrationNotActiveError("Integration not found")

        if integration.status != IntegrationStatus.ACTIVE:
            raise IntegrationNotActiveError("Integration is not active")

        # Get service and decrypt token
        service = self._get_service(integration.platform)
        await self.db.commit()  # no connection is kept while the store answers, here and below (BUG-726)
        try:
            access_token = await get_access_token(
                self.db, integration, decrypt=credential_reader(integration, decrypt_token)
            )
        except CredentialsInvalidError:
            await record_reconnect_required(self.db, integration)
            await self.db.commit()
            raise
        except ValueError as exc:
            # Not the token: the stored address of a Shopify store is none, met while renewing it.
            raise CredentialsInvalidError(
                store_url=integration.store_url,
                integration_id=str(integration.id),
                detail="the token cannot be renewed at the stored address",
            ) from exc
        callback_url = self._get_callback_url(integration.platform, integration_id)

        # WooCommerce signs with the secret each webhook is given. Shopify signs with the app's
        # client secret and must have none stored: its webhook route would verify with the
        # stored one instead and refuse every delivery.
        signing = {}
        if integration.platform == EcommercePlatform.WOOCOMMERCE:
            signing["secret"] = await self._webhook_secret(integration)

        logger.info(f"Registering webhooks for {integration.store_url}")

        # Register webhooks
        await self.db.commit()
        results = await service.register_webhooks(
            store_url=integration.store_url,
            access_token=access_token,
            callback_url=callback_url,
            **signing,
        )

        # Store webhook IDs on the integration. A failure that names a webhook is one the store
        # has and did not let be updated (WooCommerce): disconnecting deletes it too.
        webhook_ids = [r.webhook_id for r in results if r.webhook_id]

        # Disconnecting deletes the webhooks whose ids are stored. When it was done while the store
        # was being asked, the ones registered since would stay there for good.
        now = await self.db.execute(select(Integration.status).where(Integration.id == integration_id))
        if now.scalar_one_or_none() in (None, IntegrationStatus.DISCONNECTED):
            await self.db.commit()
            await service.unregister_webhooks(
                store_url=integration.store_url, access_token=access_token, webhook_ids=webhook_ids
            )
            raise IntegrationNotActiveError("Integration was disconnected")

        # The ids stored before are replaced, except those that can still be a webhook's, which
        # disconnecting has to delete: every one of them when a topic failed (which one is that
        # topic's is not known), and that of an app topic Shopify still has (shared_id, see
        # shopify_webhooks.SharedSubscription). One that was not stored is never added from there:
        # it can be the subscription of another integration of the shop.
        a_topic_failed = any(not r.success and not r.webhook_id for r in results)
        shared_ids = {getattr(r, "shared_id", None) for r in results}
        webhook_ids += [
            stored
            for stored in integration.webhook_ids or []
            if stored not in webhook_ids and (a_topic_failed or stored in shared_ids)
        ]
        if webhook_ids and webhook_ids != integration.webhook_ids:
            integration.webhook_ids = webhook_ids
            self.db.add(integration)
            await self.db.commit()

        # Log results
        success_count = sum(1 for r in results if r.success)
        logger.info(f"Registered {success_count}/{len(results)} webhooks for {integration.store_url}")

        for r in results:
            if not r.success:
                logger.warning(f"Failed to register webhook {r.topic}: {r.logged_as or r.error}")

        return results

    async def register_if_active(self, integration: Integration) -> None:
        """
        Register the webhooks of an integration that was just connected, claimed, resumed or
        given new keys, best effort: what the request did before stands whatever happens here.

        Only an ACTIVE integration gets webhooks. One nobody owns is DISCONNECTED until it is
        claimed, and a PAUSED one gets them when its merchant ends the pause.
        """
        if integration.status != IntegrationStatus.ACTIVE:
            return
        try:
            await self.register_webhooks(integration.id)
        except Exception as e:
            # The type only (R10-F): a store client's error can quote the store's addresses and answers.
            logger.warning("Auto webhook registration failed: %s", type(e).__name__)

    async def _webhook_secret(self, integration: Integration) -> str:
        """
        The secret a WooCommerce store signs this integration's deliveries with: the stored
        one, else a new random one, stored before the store hears of it. A webhook the store
        took while the registration was cut off can be verified all the same.

        Of two registrations at once the first to store a secret wins, and both use it. A
        secret saved under another ENCRYPTION_KEY cannot be read any more: it is replaced, and
        the registration gives the store's webhooks the new one.
        """
        stored = integration.webhook_secret_encrypted
        if stored:
            try:
                return decrypt_token(stored)
            except ValueError:
                logger.warning("The webhook secret of integration %s cannot be read: replacing it", integration.id)

        await self.db.execute(
            update(Integration)
            .where(Integration.id == integration.id, Integration.webhook_secret_encrypted == stored)
            .values(webhook_secret_encrypted=encrypt_token(secrets.token_urlsafe(32)))
            .execution_options(synchronize_session=False)
        )
        await self.db.commit()
        await self.db.refresh(integration, attribute_names=["webhook_secret_encrypted"])
        return decrypt_token(integration.webhook_secret_encrypted)

    async def unregister_webhooks(
        self,
        integration_id: UUID,
    ) -> bool:
        """
        Unregister all webhooks for an integration.

        Called when integration is disconnected.

        Args:
            integration_id: The integration to unregister webhooks for

        Returns:
            True if all webhooks were unregistered successfully
        """
        # Get integration
        stmt = select(Integration).where(Integration.id == integration_id)
        result = await self.db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            logger.warning(f"Integration {integration_id} not found for webhook cleanup")
            return False

        # Check if we have webhook IDs stored
        webhook_ids = getattr(integration, "webhook_ids", None) or []
        if not webhook_ids:
            logger.info(f"No webhooks to unregister for {integration.store_url}")
            return True

        # Get service and decrypt token
        service = self._get_service(integration.platform)

        # Token might be invalid if disconnecting due to auth failure
        await self.db.commit()  # no connection is kept while the store answers (BUG-726)
        try:
            access_token = await get_access_token(self.db, integration, decrypt=decrypt_token)
        except Exception:
            logger.warning(f"Could not decrypt token for webhook cleanup: {integration.store_url}")
            return False

        logger.info(f"Unregistering {len(webhook_ids)} webhooks for {integration.store_url}")

        # Unregister webhooks
        success = await service.unregister_webhooks(
            store_url=integration.store_url,
            access_token=access_token,
            webhook_ids=webhook_ids,
        )

        # Clear stored webhook IDs
        integration.webhook_ids = []
        self.db.add(integration)
        await self.db.commit()

        if success:
            logger.info(f"All webhooks unregistered for {integration.store_url}")
        else:
            logger.warning(f"Some webhooks failed to unregister for {integration.store_url}")

        return success

    async def verify_webhooks(
        self,
        integration_id: UUID,
    ) -> dict:
        """
        Verify webhooks are properly registered.

        Useful for health checks and debugging.

        Returns:
            Status dict with webhook details
        """
        stmt = select(Integration).where(Integration.id == integration_id)
        result = await self.db.execute(stmt)
        integration = result.scalars().first()

        if not integration:
            return {"status": "error", "error": "Integration not found"}

        webhook_ids = getattr(integration, "webhook_ids", None) or []

        return {
            "status": "ok",
            "integration_id": str(integration_id),
            "store_url": integration.store_url,
            "platform": integration.platform.value,
            "webhook_count": len(webhook_ids),
            "webhook_ids": webhook_ids,
            "callback_url": self._get_callback_url(integration.platform, integration_id),
        }

    def _get_service(self, platform: EcommercePlatform):
        """Get service for platform."""
        if platform == EcommercePlatform.SHOPIFY:
            return self._shopify
        elif platform == EcommercePlatform.WOOCOMMERCE:
            return self._woocommerce
        raise ValueError(f"Unsupported platform: {platform}")


# ==================== Helper Functions ====================


async def register_webhooks_for_integration(
    db: AsyncSession,
    integration_id: UUID,
) -> list[WebhookRegistration]:
    """
    Helper function to register webhooks.
    Can be called from routes or background tasks.
    """
    service = WebhookRegistrationService(db)
    return await service.register_webhooks(integration_id)


async def unregister_webhooks_for_integration(
    db: AsyncSession,
    integration_id: UUID,
) -> bool:
    """
    Helper function to unregister webhooks.
    Can be called from routes or background tasks.
    """
    service = WebhookRegistrationService(db)
    return await service.unregister_webhooks(integration_id)
