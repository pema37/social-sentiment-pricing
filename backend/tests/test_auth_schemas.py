"""
Test Suite: backend/schemas/auth.py
Covers: RegisterRequest, LoginRequest, RefreshRequest, UserResponse,
        TokenResponse, ForgotPasswordRequest, ResetPasswordRequest.

Place this file at: backend/tests/test_auth_schemas.py
Run with: pytest backend/tests/test_auth_schemas.py -v
"""

import uuid
from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from core.common_passwords import COMMON_PASSWORD
from schemas.auth import (
    ConfirmEmailRequest,
    ForgotPasswordRequest,
    LoginRequest,
    RefreshRequest,
    RegisterRequest,
    ResetPasswordRequest,
    TokenResponse,
    UserResponse,
)


def password_of(length: int) -> str:
    """One that nobody else has."""
    return ("four seldom kettles whistle, " * 5)[:length]


# =====================================================================
# RegisterRequest
# =====================================================================


class TestRegisterRequest:
    def test_valid_minimal(self):
        """Email + password is enough (full_name is optional)."""
        req = RegisterRequest(email="user@example.com", password="a-secret-of-mine")
        assert req.email == "user@example.com"
        assert req.password == "a-secret-of-mine"
        assert req.full_name is None

    def test_valid_with_full_name(self):
        req = RegisterRequest(
            email="user@example.com",
            password="a-secret-of-mine",
            full_name="Shaw Test",
        )
        assert req.full_name == "Shaw Test"

    def test_missing_email_raises(self):
        with pytest.raises(ValidationError) as exc:
            RegisterRequest(password="a-secret-of-mine")
        assert "email" in str(exc.value).lower()

    def test_missing_password_raises(self):
        with pytest.raises(ValidationError) as exc:
            RegisterRequest(email="user@example.com")
        assert "password" in str(exc.value).lower()

    def test_invalid_email_raises(self):
        with pytest.raises(ValidationError):
            RegisterRequest(email="not-an-email", password="a-secret-of-mine")

    def test_empty_email_raises(self):
        with pytest.raises(ValidationError):
            RegisterRequest(email="", password="a-secret-of-mine")

    @pytest.mark.parametrize("length", [0, 1, 7, 129])
    def test_password_of_another_length_raises(self, length):
        """8 to 128 characters, as the sign-up form and ResetPasswordRequest."""
        with pytest.raises(ValidationError):
            RegisterRequest(email="user@example.com", password=password_of(length))

    @pytest.mark.parametrize("length", [8, 128])
    def test_password_of_8_to_128_characters(self, length):
        assert len(RegisterRequest(email="user@example.com", password=password_of(length)).password) == length

    def test_email_normalized(self):
        """Pydantic EmailStr lowercases domain."""
        req = RegisterRequest(email="User@EXAMPLE.COM", password="a-secret-of-mine")
        assert "example.com" in req.email


# =====================================================================
# A common password (BUG-731)
# =====================================================================


class TestACommonPassword:
    @pytest.mark.parametrize(
        ("request_class", "field", "others"),
        [
            pytest.param(RegisterRequest, "password", {"email": "user@example.com"}, id="sign-up"),
            pytest.param(ResetPasswordRequest, "new_password", {"token": "abc123"}, id="reset"),
        ],
    )
    def test_is_refused_with_the_reason(self, request_class, field, others):
        """The sign-up page shows the text as it is: no "Value error, " in front. The type is for the frontend."""
        with pytest.raises(ValidationError) as refusal:
            request_class(**others, **{field: "password123"})

        assert [(e["type"], e["loc"], e["msg"]) for e in refusal.value.errors()] == [
            ("common_password", (field,), COMMON_PASSWORD)
        ]

    def test_that_is_too_short_as_well_is_called_too_short(self):
        with pytest.raises(ValidationError) as refusal:
            RegisterRequest(email="user@example.com", password="qwerty")

        assert [e["type"] for e in refusal.value.errors()] == ["string_too_short"]

    def test_still_signs_in(self):
        """An account made before the rule."""
        assert LoginRequest(email="user@example.com", password="password123").password == "password123"

    @pytest.mark.parametrize(
        ("request_class", "field"), [(RegisterRequest, "password"), (ResetPasswordRequest, "new_password")]
    )
    def test_the_documented_rule_is_the_length(self, request_class, field):
        """The frontend's types are generated from the OpenAPI document."""
        rule = request_class.model_json_schema()["properties"][field]

        assert (rule["type"], rule["minLength"], rule["maxLength"]) == ("string", 8, 128)


# =====================================================================
# The secrets of the requests
# =====================================================================


@pytest.mark.parametrize(
    "request_body",
    [
        RegisterRequest(email="user@example.com", password="s3cret-typed"),
        LoginRequest(email="user@example.com", password="s3cret-typed"),
        RefreshRequest(refresh_token="s3cret-typed"),
        ResetPasswordRequest(token="s3cret-typed", new_password="s3cret-typed"),
        ConfirmEmailRequest(token="s3cret-typed"),
    ],
    ids=lambda request_body: type(request_body).__name__,
)
def test_no_secret_in_the_repr(request_body):
    assert "s3cret-typed" not in repr(request_body)
    assert "s3cret-typed" not in str(request_body)


# =====================================================================
# LoginRequest
# =====================================================================


class TestLoginRequest:
    def test_valid(self):
        req = LoginRequest(email="user@example.com", password="secret")
        assert req.email == "user@example.com"
        assert req.password == "secret"

    def test_missing_email_raises(self):
        with pytest.raises(ValidationError):
            LoginRequest(password="secret")

    def test_missing_password_raises(self):
        with pytest.raises(ValidationError):
            LoginRequest(email="user@example.com")

    def test_invalid_email_raises(self):
        with pytest.raises(ValidationError):
            LoginRequest(email="bad", password="secret")

    def test_both_missing_raises(self):
        with pytest.raises(ValidationError):
            LoginRequest()


# =====================================================================
# RefreshRequest
# =====================================================================


class TestRefreshRequest:
    def test_valid(self):
        req = RefreshRequest(refresh_token="eyJhbGciOiJIUzI1NiJ9.test")
        assert req.refresh_token == "eyJhbGciOiJIUzI1NiJ9.test"

    def test_missing_token_raises(self):
        with pytest.raises(ValidationError):
            RefreshRequest()

    def test_empty_string_accepted(self):
        """Empty string passes Pydantic — validation is in the endpoint."""
        req = RefreshRequest(refresh_token="")
        assert req.refresh_token == ""


# =====================================================================
# TokenResponse
# =====================================================================


class TestTokenResponse:
    def test_valid_minimal(self):
        """Only access_token required; refresh_token optional."""
        resp = TokenResponse(access_token="abc123")
        assert resp.access_token == "abc123"
        assert resp.refresh_token is None
        assert resp.token_type == "bearer"

    def test_valid_with_refresh(self):
        resp = TokenResponse(access_token="abc", refresh_token="def")
        assert resp.refresh_token == "def"

    def test_default_token_type(self):
        resp = TokenResponse(access_token="abc")
        assert resp.token_type == "bearer"

    def test_custom_token_type(self):
        resp = TokenResponse(access_token="abc", token_type="custom")
        assert resp.token_type == "custom"

    def test_missing_access_token_raises(self):
        with pytest.raises(ValidationError):
            TokenResponse()


# =====================================================================
# UserResponse
# =====================================================================


class TestUserResponse:
    @pytest.fixture
    def valid_user_data(self):
        return {
            "id": uuid.uuid4(),
            "email": "test@example.com",
            "role": "USER",
            "is_active": True,
            "email_verified": False,
            "created_at": datetime.now(UTC),
        }

    def test_valid_minimal(self, valid_user_data):
        resp = UserResponse(**valid_user_data)
        assert resp.email == "test@example.com"
        assert resp.role == "USER"
        assert resp.is_active is True
        assert resp.username is None
        assert resp.full_name is None
        assert resp.updated_at is None

    def test_valid_full(self, valid_user_data):
        data = {
            **valid_user_data,
            "username": "testuser",
            "full_name": "Test User",
            "updated_at": datetime.now(UTC),
        }
        resp = UserResponse(**data)
        assert resp.username == "testuser"
        assert resp.full_name == "Test User"
        assert resp.updated_at is not None

    def test_missing_id_raises(self):
        with pytest.raises(ValidationError):
            UserResponse(
                email="t@t.com",
                role="USER",
                is_active=True,
                created_at=datetime.now(UTC),
            )

    def test_missing_email_raises(self, valid_user_data):
        del valid_user_data["email"]
        with pytest.raises(ValidationError):
            UserResponse(**valid_user_data)

    def test_invalid_email_raises(self, valid_user_data):
        valid_user_data["email"] = "not-email"
        with pytest.raises(ValidationError):
            UserResponse(**valid_user_data)

    def test_missing_role_raises(self, valid_user_data):
        del valid_user_data["role"]
        with pytest.raises(ValidationError):
            UserResponse(**valid_user_data)

    def test_missing_created_at_raises(self, valid_user_data):
        del valid_user_data["created_at"]
        with pytest.raises(ValidationError):
            UserResponse(**valid_user_data)

    def test_uuid_as_string_accepted(self):
        """UUID can be passed as string — Pydantic coerces it."""
        resp = UserResponse(
            id="12345678-1234-5678-1234-567812345678",
            email="t@t.com",
            role="USER",
            is_active=True,
            email_verified=False,
            created_at=datetime.now(UTC),
        )
        assert isinstance(resp.id, uuid.UUID)


# =====================================================================
# ForgotPasswordRequest
# =====================================================================


class TestForgotPasswordRequest:
    def test_valid(self):
        req = ForgotPasswordRequest(email="user@example.com")
        assert req.email == "user@example.com"

    def test_missing_email_raises(self):
        with pytest.raises(ValidationError):
            ForgotPasswordRequest()

    def test_invalid_email_raises(self):
        with pytest.raises(ValidationError):
            ForgotPasswordRequest(email="nope")


# =====================================================================
# ResetPasswordRequest
# =====================================================================


class TestResetPasswordRequest:
    def test_valid(self):
        req = ResetPasswordRequest(token="abc123", new_password="a-new-one-of-mine")
        assert req.token == "abc123"
        assert req.new_password == "a-new-one-of-mine"

    def test_password_at_min_length_accepted(self):
        """Exactly 8 characters is the shortest accepted password."""
        req = ResetPasswordRequest(token="abc123", new_password="new-1-of")
        assert req.new_password == "new-1-of"

    def test_password_below_min_length_raises(self):
        """BUG-157: the 8-character minimum is enforced by the schema, not the route."""
        with pytest.raises(ValidationError) as exc:
            ResetPasswordRequest(token="abc123", new_password="newpass")
        assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(("new_password",), "string_too_short")]

    def test_empty_password_raises(self):
        with pytest.raises(ValidationError) as exc:
            ResetPasswordRequest(token="abc123", new_password="")
        assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(("new_password",), "string_too_short")]

    def test_missing_token_raises(self):
        with pytest.raises(ValidationError) as exc:
            ResetPasswordRequest(new_password="a-new-one-of-mine")
        assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(("token",), "missing")]

    def test_missing_password_raises(self):
        with pytest.raises(ValidationError) as exc:
            ResetPasswordRequest(token="abc123")
        assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(("new_password",), "missing")]

    def test_both_missing_raises(self):
        with pytest.raises(ValidationError):
            ResetPasswordRequest()
