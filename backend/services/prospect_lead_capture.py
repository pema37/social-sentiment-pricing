"""
Prospect Lead Capture Service

Captures leads from the Free Pricing Audit and pushes them to HubSpot CRM.
Falls back to logging if HubSpot is not configured.

The visitor's e-mail address is written to the log only where the log is the one place that
keeps the lead: without HubSpot, or when HubSpot did not take it (BUG-1093; it stood in every line).

Environment variables:
  HUBSPOT_API_KEY — HubSpot private app access token
"""

import httpx

from core.config import settings
from core.logging import get_logger

logger = get_logger(__name__)

HUBSPOT_CONTACTS_URL = "https://api.hubapi.com/crm/v3/objects/contacts"


def _printable(value: str | None) -> str | None:
    """
    `value` with every non-printable character written as its escape (ESC as \\x1b).

    The store URL and the company name come from an anonymous caller. The console log
    format prints a value as it is, so an escape sequence in either reached the terminal
    of whoever reads the logs. Printable text, accents and all, is left alone, so the
    JSON log keeps the same values as before.
    """
    if value is None or value.isprintable():
        return value
    return "".join(character if character.isprintable() else repr(character)[1:-1] for character in value)


async def capture_lead(
    email: str,
    company_name: str | None = None,
    store_url: str | None = None,
    source: str = "free_pricing_audit",
) -> bool:
    """
    Capture a prospect lead.

    1. If HUBSPOT_API_KEY is set, creates/updates a HubSpot contact
    2. Logs the lead, with the address only when HubSpot does not have it

    Returns True if CRM push succeeded (or was skipped), False on error.
    """
    lead = {"company": _printable(company_name), "store_url": _printable(store_url), "source": source}

    # Push to HubSpot if configured
    if not settings.HUBSPOT_API_KEY:
        logger.info("Lead captured", email=email, **lead)
        logger.debug("HUBSPOT_API_KEY not set — skipping CRM push")
        return True
    logger.info("Lead captured", **lead)

    try:
        properties = {
            "email": email,
            "lead_source": source,
        }
        if company_name:
            properties["company"] = company_name
        if store_url:
            properties["website"] = store_url

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                HUBSPOT_CONTACTS_URL,
                headers={
                    "Authorization": f"Bearer {settings.HUBSPOT_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={"properties": properties},
            )

            if resp.status_code == 409:
                # Contact already exists — update instead
                logger.info("HubSpot contact already exists, updating")
                # Extract existing contact ID from conflict response
                conflict_data = resp.json()
                existing_id = conflict_data.get("message", "").split("Existing ID: ")[-1].strip()

                if existing_id and existing_id.isdigit():
                    update_resp = await client.patch(
                        f"{HUBSPOT_CONTACTS_URL}/{existing_id}",
                        headers={
                            "Authorization": f"Bearer {settings.HUBSPOT_API_KEY}",
                            "Content-Type": "application/json",
                        },
                        json={"properties": properties},
                    )
                    update_resp.raise_for_status()
                    logger.info(f"HubSpot contact updated: {existing_id}")
                return True

            resp.raise_for_status()
            contact_id = resp.json().get("id")
            logger.info(f"HubSpot contact created: {contact_id}")
            return True

    except Exception as e:
        status = e.response.status_code if isinstance(e, httpx.HTTPStatusError) else None
        logger.error("HubSpot CRM push failed", error_type=type(e).__name__, status_code=status)
        # Don't block the PDF generation — log and move on. The log is all that has this lead now.
        logger.info("Lead not in HubSpot", email=email, **lead)
        return False
