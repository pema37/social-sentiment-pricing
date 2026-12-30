# backend/schemas/auth.py

"""
Auth Schemas.

PATCHED (2025-01-07): Added RefreshRequest and refresh_token to TokenResponse.
"""

from datetime import datetime
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

# The passwords and tokens of the requests are out of their repr (BUG-352): an error event may
# carry the route's frame variables as their repr, and a scrubber filters variables by name only.

# Text PostgreSQL can hold: no NUL and, as for every text with a rule, no lone surrogate.
StorableText = Annotated[str, Field(pattern=r"^[^\x00]*$")]


class RegisterRequest(BaseModel):
    email: EmailStr
    # The rule of the sign-up form and of ResetPasswordRequest.
    password: str = Field(..., min_length=8, max_length=128, repr=False)
    full_name: StorableText | None = Field(default=None, max_length=255)


class LoginRequest(BaseModel):
    email: EmailStr
    # No rule of length: an older account may have a password of another length.
    password: str = Field(..., repr=False)


class RefreshRequest(BaseModel):
    """NEW: Refresh token request payload."""

    refresh_token: str = Field(..., repr=False)


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: UUID
    email: EmailStr
    username: str | None = None
    full_name: str | None = None
    role: str
    is_active: bool
    email_verified: bool
    created_at: datetime
    updated_at: datetime | None = None


class TokenResponse(BaseModel):
    access_token: str
    refresh_token: str | None = None  # NEW: Optional for backwards compatibility
    token_type: str = "bearer"


class ForgotPasswordRequest(BaseModel):
    email: EmailStr


class ConfirmEmailRequest(BaseModel):
    token: str = Field(..., repr=False)


class ResetPasswordRequest(BaseModel):
    token: str = Field(..., repr=False)
    # At most 128 (BUG-352): bcrypt reads only the first 72 bytes, and the password hasher
    # raised (an answer 500) for more than 4096 characters.
    new_password: str = Field(..., min_length=8, max_length=128, repr=False)
