"""
Test Suite: backend/core/deps.py
Covers: oauth2_scheme config, get_current_user, require_admin.

get_current_user takes the JWT from the Authorization header when the request
carries a bearer token, and from the httpOnly ``ssp_access_token`` cookie (BUG-001)
only when it carries none, so every call needs the incoming Request alongside the
header token. Until 2026-12-15 the cookie came first (review F1: inside the Shopify
admin the app signs in with a bearer token, and a cookie of the standalone site, of
whichever account, must not answer in its place).

NOTE: db/session.py creates async engines at import time, which fails
in test environments without asyncpg. We mock the module in sys.modules
before importing core.deps.

Place at: backend/tests/test_deps.py
Run: pytest backend/tests/test_deps.py -v
"""

import sys
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import HTTPException, Request

# =====================================================================
# Import Isolation: mock db.session before importing core.deps
# =====================================================================

# Save originals so we can restore if needed
_original_db_session = sys.modules.get("db.session")

# Create a mock db.session module with a mock get_session
_mock_session_module = MagicMock()
_mock_session_module.get_session = AsyncMock()
sys.modules.setdefault("db.session", _mock_session_module)

# Now safe to import core.deps (it does `from db.session import get_session`)
from core.deps import get_current_user, oauth2_scheme, require_admin

# =====================================================================
# Helpers
# =====================================================================

# Name of the httpOnly cookie set by the login/refresh endpoints.
ACCESS_COOKIE = "ssp_access_token"


def make_request(cookies=None, authorization=None, method="GET"):
    """Build a real Starlette Request carrying the given cookies / Authorization header."""
    headers = []
    if cookies:
        cookie_header = "; ".join(f"{name}={value}" for name, value in cookies.items())
        headers.append((b"cookie", cookie_header.encode()))
    if authorization:
        headers.append((b"authorization", authorization.encode()))
    return Request({"type": "http", "method": method, "path": "/", "headers": headers})


def make_mock_user(user_id=None, is_active=True, role="USER"):
    """Create a mock User object."""
    user = MagicMock()
    user.id = user_id or uuid4()
    user.is_active = is_active
    user.role = role
    user.email = "test@example.com"
    return user


def make_mock_db(user=None):
    """Create a mock AsyncSession that returns the given user."""
    db = AsyncMock()
    result = MagicMock()
    scalars = MagicMock()
    scalars.first.return_value = user
    result.scalars.return_value = scalars
    db.execute.return_value = result
    return db


# =====================================================================
# oauth2_scheme
# =====================================================================


class TestOAuth2Scheme:
    def test_token_url(self):
        assert oauth2_scheme.model.flows.password.tokenUrl == "/api/v1/auth/login/oauth"

    @pytest.mark.asyncio
    async def test_missing_authorization_header_does_not_raise(self):
        """auto_error=False: a cookie-only request must reach get_current_user, not 401 here."""
        assert await oauth2_scheme(make_request()) is None

    @pytest.mark.asyncio
    async def test_bearer_header_is_extracted(self):
        assert await oauth2_scheme(make_request(authorization="Bearer header-token")) == "header-token"


# =====================================================================
# get_current_user
# =====================================================================


class TestGetCurrentUser:
    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_valid_token_returns_user(self, mock_decode):
        """Authorization header fallback: no cookie, bearer token only."""
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        user = make_mock_user(user_id=user_id)
        db = make_mock_db(user=user)

        result = await get_current_user(request=make_request(), token="valid-token", db=db)
        assert result.id == user_id
        mock_decode.assert_called_once_with("valid-token")

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_cookie_token_returns_user(self, mock_decode):
        """The httpOnly cookie alone authenticates (browser flow, no Authorization header)."""
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        user = make_mock_user(user_id=user_id)
        db = make_mock_db(user=user)
        request = make_request(cookies={ACCESS_COOKIE: "cookie-token"})

        result = await get_current_user(request=request, token=None, db=db)
        assert result.id == user_id
        mock_decode.assert_called_once_with("cookie-token")

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_header_takes_precedence_over_cookie(self, mock_decode):
        """
        A request with a bearer token is that token's, and the cookie is not read.
        (Until 2026-12-15 this test pinned the opposite: test_cookie_takes_precedence_over_header.)
        """
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        user = make_mock_user(user_id=user_id)
        db = make_mock_db(user=user)
        request = make_request(cookies={ACCESS_COOKIE: "cookie-token"})

        result = await get_current_user(request=request, token="header-token", db=db)
        assert result.id == user_id
        mock_decode.assert_called_once_with("header-token")

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_invalid_header_token_is_not_rescued_by_the_cookie(self, mock_decode):
        """An invalid or expired bearer is 401 even when the cookie is valid."""
        user_id = uuid4()
        mock_decode.side_effect = lambda token: (
            {"sub": str(user_id), "type": "access"} if token == "cookie-token" else None
        )
        db = make_mock_db(user=make_mock_user(user_id=user_id))
        request = make_request(cookies={ACCESS_COOKIE: "cookie-token"})

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=request, token="bad-header-token", db=db)
        assert exc_info.value.status_code == 401
        mock_decode.assert_called_once_with("bad-header-token")
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_empty_header_token_is_not_rescued_by_the_cookie(self, mock_decode):
        """``Authorization: Bearer`` with nothing after it (oauth2_scheme gives "") is a bad bearer."""
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        db = make_mock_db(user=make_mock_user(user_id=user_id))
        request = make_request(cookies={ACCESS_COOKIE: "cookie-token"})

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=request, token="", db=db)
        assert exc_info.value.status_code == 401
        mock_decode.assert_not_called()
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("core.deps.refuse_cross_site_origin")
    @patch("core.deps.decode_access_token")
    async def test_origin_is_checked_when_the_cookie_authenticates(self, mock_decode, mock_refuse):
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        db = make_mock_db(user=make_mock_user(user_id=user_id))
        request = make_request(cookies={ACCESS_COOKIE: "cookie-token"}, method="POST")

        await get_current_user(request=request, token=None, db=db)
        mock_refuse.assert_called_once_with(request)

    @pytest.mark.asyncio
    @patch("core.deps.refuse_cross_site_origin")
    @patch("core.deps.decode_access_token")
    async def test_origin_is_not_checked_when_the_header_authenticates(self, mock_decode, mock_refuse):
        """The cookie is on the request but is not what authenticates it: its rule does not apply."""
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        db = make_mock_db(user=make_mock_user(user_id=user_id))
        request = make_request(cookies={ACCESS_COOKIE: "cookie-token"}, method="POST")

        result = await get_current_user(request=request, token="header-token", db=db)
        assert result.id == user_id
        mock_refuse.assert_not_called()
        mock_decode.assert_called_once_with("header-token")

    @pytest.mark.asyncio
    @patch("core.deps.refuse_cross_site_origin")
    @patch("core.deps.decode_access_token")
    async def test_origin_is_not_checked_for_reading_with_the_cookie(self, mock_decode, mock_refuse):
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        db = make_mock_db(user=make_mock_user(user_id=user_id))
        request = make_request(cookies={ACCESS_COOKIE: "cookie-token"}, method="GET")

        await get_current_user(request=request, token=None, db=db)
        mock_refuse.assert_not_called()

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_no_cookie_and_no_header_raises_401(self, mock_decode):
        db = make_mock_db()

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=make_request(), token=None, db=db)
        assert exc_info.value.status_code == 401
        mock_decode.assert_not_called()
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_other_cookies_do_not_authenticate(self, mock_decode):
        """Only ssp_access_token is read — the refresh cookie is not an access credential."""
        db = make_mock_db()
        request = make_request(cookies={"ssp_refresh_token": "refresh-token"})

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=request, token=None, db=db)
        assert exc_info.value.status_code == 401
        mock_decode.assert_not_called()
        db.execute.assert_not_awaited()

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_invalid_token_raises_401(self, mock_decode):
        mock_decode.return_value = None
        db = make_mock_db()

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=make_request(), token="bad-token", db=db)
        assert exc_info.value.status_code == 401
        mock_decode.assert_called_once_with("bad-token")

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_invalid_cookie_token_raises_401(self, mock_decode):
        mock_decode.return_value = None
        db = make_mock_db()
        request = make_request(cookies={ACCESS_COOKIE: "bad-cookie-token"})

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=request, token=None, db=db)
        assert exc_info.value.status_code == 401
        mock_decode.assert_called_once_with("bad-cookie-token")

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_missing_sub_raises_401(self, mock_decode):
        mock_decode.return_value = {"type": "access"}  # no "sub"
        db = make_mock_db()

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=make_request(), token="token", db=db)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_invalid_uuid_sub_raises_401(self, mock_decode):
        mock_decode.return_value = {"sub": "not-a-uuid", "type": "access"}
        db = make_mock_db()

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=make_request(), token="token", db=db)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_user_not_found_raises_401(self, mock_decode):
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        db = make_mock_db(user=None)

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=make_request(), token="token", db=db)
        assert exc_info.value.status_code == 401

    @pytest.mark.asyncio
    @patch("core.deps.decode_access_token")
    async def test_inactive_user_raises_403(self, mock_decode):
        user_id = uuid4()
        mock_decode.return_value = {"sub": str(user_id), "type": "access"}
        user = make_mock_user(user_id=user_id, is_active=False)
        db = make_mock_db(user=user)

        with pytest.raises(HTTPException) as exc_info:
            await get_current_user(request=make_request(), token="token", db=db)
        assert exc_info.value.status_code == 403
        assert "Inactive" in exc_info.value.detail


# =====================================================================
# require_admin
# =====================================================================


class TestRequireAdmin:
    @pytest.mark.asyncio
    async def test_admin_passes(self):
        admin = make_mock_user(role="ADMIN")
        result = await require_admin(current_user=admin)
        assert result.role == "ADMIN"

    @pytest.mark.asyncio
    async def test_non_admin_raises_403(self):
        user = make_mock_user(role="USER")
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(current_user=user)
        assert exc_info.value.status_code == 403
        assert "permissions" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    async def test_other_role_raises_403(self):
        user = make_mock_user(role="VIEWER")
        with pytest.raises(HTTPException) as exc_info:
            await require_admin(current_user=user)
        assert exc_info.value.status_code == 403
