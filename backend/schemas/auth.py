# backend/schemas/auth.py

"""
Auth Schemas.

PATCHED (2025-01-07): Added RefreshRequest and refresh_token to TokenResponse.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str
    full_name: str | None = None


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class RefreshRequest(BaseModel):
    """NEW: Refresh token request payload."""

    refresh_token: str


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    email: EmailStr
    username: str | None = None
    full_name: str | None = None
    role: str
    is_active: bool
    created_at: datetime
    updated_at: datetime | None = None


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str | None = None  # NEW: Optional for backwards compatibility
    token_type: str = "bearer"


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ResetPasswordRequest(BaseModel):
    # Out of the repr (BUG-352): an error event sends the route's frame variables to Sentry as
    # their repr, and its scrubber filters variables by name only.
    token: str = Field(..., repr=False)
    # At most 128 (BUG-352): bcrypt reads only the first 72 bytes, and the password hasher
    # raised (an answer 500) for more than 4096 characters.
    new_password: str = Field(..., min_length=8, max_length=128, repr=False)
