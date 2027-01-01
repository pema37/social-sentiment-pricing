# backend/api/v1/routes/payments/wallet.py

"""
Wallet Management Endpoints

Handles BSV wallet address management for MNEE payments.

FIX (2026-12-11, auth-rv-2): a failed balance lookup answered 502 with the exception's text
(the MNEE API's or the HTTP client's message), which the frontend shows. It is logged, and
the answer is a fixed text.

FIX (2026-12-24, BUG-726): no database connection is kept while the MNEE API is asked for a balance.

FIX (2026-12-30, BUG-1064): PUT /payments/wallet asked for the MNEE service to check the address, and
ignored its answer: without MNEE_API_KEY it answered 500, and an address with a character that no
address has was stored. The format is checked with the request, which needs no settings.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import get_current_user, get_user_and_release_connection
from db.session import get_session
from models.user import User
from services.payment import MneeService, MneeValidationError, get_mnee_service

logger = logging.getLogger(__name__)

router = APIRouter(tags=["payments"])


# =============================================================================
# SCHEMAS
# =============================================================================


class WalletAddressUpdate(BaseModel):
    """Request schema for updating wallet address."""

    bsv_wallet_address: str

    @field_validator("bsv_wallet_address")
    @classmethod
    def validate_bsv_address(cls, v: str) -> str:
        """Validate BSV address format."""
        if not v:
            raise ValueError("BSV wallet address is required")

        # Reject Ethereum addresses explicitly
        if v.startswith("0x"):
            raise ValueError(
                'Ethereum addresses (0x...) are not supported. MNEE uses BSV addresses starting with "1" or "3".'
            )

        # BSV addresses start with 1 or 3
        if not v.startswith("1") and not v.startswith("3"):
            raise ValueError('BSV address must start with "1" or "3"')

        # BSV addresses are 25-34 characters
        if len(v) < 25 or len(v) > 34:
            raise ValueError("BSV address must be 25-34 characters")

        # What is left of the service's check: the characters
        if not MneeService.validate_bsv_address(v):
            raise ValueError("BSV address has a character that no address has")

        return v


class WalletInfo(BaseModel):
    """Response schema for wallet info."""

    bsv_wallet_address: str | None
    balance: str | None = None
    balance_raw: int | None = None


class BalanceInfo(BaseModel):
    """Response schema for balance check."""

    address: str
    balance: str
    balance_raw: int


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.get("/wallet", response_model=WalletInfo)
async def get_wallet(
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Get current user's wallet address and balance.
    """
    balance = None
    balance_raw = None

    # If user has a wallet, fetch balance
    if current_user.bsv_wallet_address:
        try:
            mnee_service = get_mnee_service()
            balance_data = await mnee_service.get_balance(current_user.bsv_wallet_address)
            balance = balance_data.get("balance")
            balance_raw = balance_data.get("balance_raw")
        except Exception:
            # Balance fetch failed, but we can still return the address
            pass

    return WalletInfo(
        bsv_wallet_address=current_user.bsv_wallet_address,
        balance=balance,
        balance_raw=balance_raw,
    )


@router.put("/wallet", response_model=WalletInfo)
async def update_wallet(
    data: WalletAddressUpdate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """
    Update user's BSV wallet address.
    """
    # Update user's wallet address
    current_user.bsv_wallet_address = data.bsv_wallet_address
    session.add(current_user)
    await session.commit()
    await session.refresh(current_user)
    await session.commit()

    # Fetch balance for the new address
    balance = None
    balance_raw = None
    try:
        balance_data = await get_mnee_service().get_balance(data.bsv_wallet_address)
        balance = balance_data.get("balance")
        balance_raw = balance_data.get("balance_raw")
    except Exception:
        pass

    return WalletInfo(
        bsv_wallet_address=current_user.bsv_wallet_address,
        balance=balance,
        balance_raw=balance_raw,
    )


@router.delete("/wallet", status_code=status.HTTP_204_NO_CONTENT)
async def remove_wallet(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
):
    """
    Remove user's wallet address.
    """
    current_user.bsv_wallet_address = None
    session.add(current_user)
    await session.commit()


@router.get("/balance/{address}", response_model=BalanceInfo)
async def check_balance(
    address: str,
    current_user: User = Depends(get_user_and_release_connection),
):
    """
    Check balance for any BSV address.
    """
    try:
        balance_data = await get_mnee_service().get_balance(address)  # refuses what is no address

        return BalanceInfo(
            address=address,
            balance=balance_data.get("balance", "0"),
            balance_raw=balance_data.get("balance_raw", 0),
        )
    except MneeValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except Exception as e:
        # The exception's text stays in the log.
        logger.exception("Balance lookup failed for user %s", current_user.id)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to fetch the balance.",
        ) from e
