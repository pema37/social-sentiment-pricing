"""
Test Suite: backend/core/config.py
Covers: Settings class — defaults, required fields, env var parsing,
        startup validation (JWT secret length, Fernet ENCRYPTION_KEY),
        CORS origins list property, path resolution.

Place at: backend/tests/test_config.py
Run: pytest backend/tests/test_config.py -v
"""

import base64
import os
import sys
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

# Settings validates ENCRYPTION_KEY at load time: it must be a Fernet key, i.e.
# url-safe base64 of exactly 32 bytes. Encoded from a readable placeholder so it
# is obviously a test value and not a real secret.
VALID_ENCRYPTION_KEY = base64.urlsafe_b64encode(b"test-encryption-key-32-bytes-ok!").decode()

# Required env vars that have no defaults
REQUIRED_ENV = {
    "DATABASE_URL": "postgresql+asyncpg://user:pass@localhost/testdb",
    "JWT_SECRET_KEY": "test-secret-key-for-testing-only",  # 32 chars: the enforced minimum
    "ENCRYPTION_KEY": VALID_ENCRYPTION_KEY,
}


def _get_settings_class():
    """Get the real Settings class, cleaning up MagicMock pollution if needed."""
    if isinstance(sys.modules.get("core.config"), MagicMock):
        del sys.modules["core.config"]
    from core.config import Settings

    return Settings


def _env_without_settings_vars(Settings):
    """Copy of the process environment minus every variable Settings would read."""
    # pydantic-settings matches env var names case-insensitively by default.
    fields = {name.lower() for name in Settings.model_fields}
    return {key: value for key, value in os.environ.items() if key.lower() not in fields}


def make_settings(**overrides):
    """Create Settings from the required values + overrides and nothing else.

    Neither the .env file nor the process environment is consulted, so a
    "default" is the value declared in core/config.py and not whatever the shell
    or the CI job exports (CI sets ENVIRONMENT=test, REDIS_URL, API keys, ...).
    """
    Settings = _get_settings_class()
    env = {**REQUIRED_ENV, **overrides}
    with patch.dict(os.environ, _env_without_settings_vars(Settings), clear=True):
        return Settings(**env, _env_file=None)


# =====================================================================
# Path Constants
# =====================================================================


class TestPathConstants:
    def test_backend_dir_exists(self):
        if isinstance(sys.modules.get("core.config"), MagicMock):
            del sys.modules["core.config"]
        from core.config import BACKEND_DIR

        assert BACKEND_DIR.is_dir()

    def test_env_file_path(self):
        if isinstance(sys.modules.get("core.config"), MagicMock):
            del sys.modules["core.config"]
        from core.config import BACKEND_DIR, ENV_FILE

        assert ENV_FILE == BACKEND_DIR / ".env"


# =====================================================================
# Required Fields
# =====================================================================


class TestRequiredFields:
    """Verify DATABASE_URL, JWT_SECRET_KEY, ENCRYPTION_KEY are required (no defaults)."""

    def test_database_url_is_required(self):
        Settings = _get_settings_class()
        field = Settings.model_fields["DATABASE_URL"]
        assert field.is_required(), "DATABASE_URL should have no default"

    def test_jwt_secret_is_required(self):
        Settings = _get_settings_class()
        field = Settings.model_fields["JWT_SECRET_KEY"]
        assert field.is_required(), "JWT_SECRET_KEY should have no default"

    def test_encryption_key_is_required(self):
        Settings = _get_settings_class()
        field = Settings.model_fields["ENCRYPTION_KEY"]
        assert field.is_required(), "ENCRYPTION_KEY should have no default"

    def test_all_required_provided(self):
        s = make_settings()
        assert s.DATABASE_URL == REQUIRED_ENV["DATABASE_URL"]
        assert s.JWT_SECRET_KEY == REQUIRED_ENV["JWT_SECRET_KEY"]
        assert s.ENCRYPTION_KEY == REQUIRED_ENV["ENCRYPTION_KEY"]


# =====================================================================
# Application Defaults
# =====================================================================


class TestApplicationDefaults:
    def test_app_name(self):
        s = make_settings()
        assert s.APP_NAME == "Social Sentiment Pricing API"

    def test_app_version(self):
        s = make_settings()
        assert s.APP_VERSION == "0.1.0"

    def test_debug_default(self):
        s = make_settings()
        assert s.DEBUG is False

    def test_environment_default(self):
        s = make_settings()
        assert s.ENVIRONMENT == "development"

    def test_debug_override(self):
        s = make_settings(DEBUG=True)
        assert s.DEBUG is True

    def test_environment_override(self):
        s = make_settings(ENVIRONMENT="production")
        assert s.ENVIRONMENT == "production"


# =====================================================================
# URL Defaults
# =====================================================================


class TestURLDefaults:
    def test_backend_url(self):
        s = make_settings()
        assert s.BACKEND_URL == "http://localhost:8000"

    def test_frontend_url(self):
        s = make_settings()
        assert s.FRONTEND_URL == "http://localhost:3000"


# =====================================================================
# JWT / Security Defaults
# =====================================================================


class TestSecurityDefaults:
    def test_algorithm(self):
        s = make_settings()
        assert s.ALGORITHM == "HS256"

    def test_access_token_expire(self):
        s = make_settings()
        assert s.ACCESS_TOKEN_EXPIRE_MINUTES == 60

    def test_reset_token_expire(self):
        s = make_settings()
        assert s.RESET_TOKEN_EXPIRE_MINUTES == 30

    def test_access_token_override(self):
        s = make_settings(ACCESS_TOKEN_EXPIRE_MINUTES=120)
        assert s.ACCESS_TOKEN_EXPIRE_MINUTES == 120


# =====================================================================
# Startup Validation (JWT secret length, Fernet ENCRYPTION_KEY)
# =====================================================================


class TestJWTSecretValidation:
    """JWT_SECRET_KEY shorter than 32 characters is rejected at load time (BUG-135)."""

    def test_short_secret_rejected(self):
        with pytest.raises(ValidationError, match="JWT_SECRET_KEY too short"):
            make_settings(JWT_SECRET_KEY="a" * 31)

    def test_minimum_length_secret_accepted(self):
        s = make_settings(JWT_SECRET_KEY="a" * 32)
        assert s.JWT_SECRET_KEY == "a" * 32


class TestEncryptionKeyValidation:
    """ENCRYPTION_KEY must be a Fernet key: url-safe base64 of exactly 32 bytes (BUG-010, AP-001)."""

    def test_accepted_key_works_with_fernet(self):
        s = make_settings()
        cipher = Fernet(s.ENCRYPTION_KEY.encode())
        assert cipher.decrypt(cipher.encrypt(b"access-token")) == b"access-token"

    def test_generated_fernet_key_accepted(self):
        key = Fernet.generate_key().decode()
        s = make_settings(ENCRYPTION_KEY=key)
        assert s.ENCRYPTION_KEY == key

    def test_plain_string_rejected(self):
        # The value this suite used before the validator existed: it is not base64
        # of 32 bytes, so it could never have been used to build a Fernet cipher.
        with pytest.raises(ValidationError, match="Fernet requires exactly 32"):
            make_settings(ENCRYPTION_KEY="test-encryption-key-32chars-long!")

    def test_hex_string_rejected(self):
        # secrets.token_hex(32) is the classic mistake: 64 hex chars decode to 48 bytes.
        with pytest.raises(ValidationError, match="Fernet requires exactly 32"):
            make_settings(ENCRYPTION_KEY="0123456789abcdef" * 4)

    def test_malformed_base64_rejected(self):
        with pytest.raises(ValidationError, match="not valid base64url"):
            make_settings(ENCRYPTION_KEY="abcde")

    def test_empty_key_rejected(self):
        with pytest.raises(ValidationError, match="ENCRYPTION_KEY is required"):
            make_settings(ENCRYPTION_KEY="")


# =====================================================================
# CORS
# =====================================================================


class TestCORS:
    def test_cors_default(self):
        # BUG-056: the default is the local dev origins, never the "*" wildcard.
        s = make_settings()
        assert s.CORS_ORIGINS == "http://localhost:3000,http://localhost:5173"

    def test_cors_origins_list_default(self):
        s = make_settings()
        assert s.cors_origins_list == ["http://localhost:3000", "http://localhost:5173"]

    def test_cors_origins_list_wildcard(self):
        # The wildcard still parses, but only when it is configured explicitly.
        s = make_settings(CORS_ORIGINS="*")
        assert s.cors_origins_list == ["*"]

    def test_cors_origins_list_multiple(self):
        s = make_settings(CORS_ORIGINS="http://localhost:3000,http://localhost:5173")
        assert s.cors_origins_list == ["http://localhost:3000", "http://localhost:5173"]

    def test_cors_origins_list_trims_whitespace(self):
        s = make_settings(CORS_ORIGINS="http://a.com , http://b.com , http://c.com")
        assert s.cors_origins_list == ["http://a.com", "http://b.com", "http://c.com"]

    def test_cors_origins_single(self):
        s = make_settings(CORS_ORIGINS="https://actualprice.app")
        assert s.cors_origins_list == ["https://actualprice.app"]


# =====================================================================
# Redis / Celery Defaults
# =====================================================================


class TestRedisDefaults:
    def test_redis_url(self):
        s = make_settings()
        assert s.REDIS_URL == "redis://localhost:6379/0"

    def test_celery_broker(self):
        s = make_settings()
        assert s.CELERY_BROKER_URL == "redis://localhost:6379/1"


# =====================================================================
# Monitoring Defaults
# =====================================================================


class TestMonitoringDefaults:
    def test_sentry_dsn_none(self):
        s = make_settings()
        assert s.SENTRY_DSN is None

    def test_sentry_traces_rate(self):
        s = make_settings()
        assert s.SENTRY_TRACES_SAMPLE_RATE == 0.1

    def test_log_level(self):
        s = make_settings()
        assert s.LOG_LEVEL == "INFO"

    def test_log_format(self):
        s = make_settings()
        assert s.LOG_FORMAT == "json"


# =====================================================================
# External API Defaults (all Optional, None)
# =====================================================================


class TestExternalAPIDefaults:
    """
    Optional API keys default to None. They are usually set in the real
    environment (CI exports fake ones), which make_settings() does not read.
    We also test that (a) the field accepts None and (b) it accepts a string value.
    """

    def test_optional_keys_default_to_none(self):
        s = make_settings()
        assert s.OPENAI_API_KEY is None
        assert s.GEMINI_API_KEY is None
        assert s.YOUCOM_API_KEY is None
        assert s.REDDIT_CLIENT_ID is None
        assert s.REDDIT_CLIENT_SECRET is None
        assert s.TWITTER_BEARER_TOKEN is None
        assert s.SHOPIFY_CLIENT_ID is None
        assert s.SHOPIFY_CLIENT_SECRET is None

    def test_optional_keys_accept_none(self):
        s = make_settings(
            OPENAI_API_KEY=None,
            GEMINI_API_KEY=None,
            YOUCOM_API_KEY=None,
            REDDIT_CLIENT_ID=None,
            REDDIT_CLIENT_SECRET=None,
            TWITTER_BEARER_TOKEN=None,
            SHOPIFY_CLIENT_ID=None,
            SHOPIFY_CLIENT_SECRET=None,
        )
        assert s.OPENAI_API_KEY is None
        assert s.GEMINI_API_KEY is None
        assert s.SHOPIFY_CLIENT_ID is None

    def test_optional_keys_accept_values(self):
        s = make_settings(
            OPENAI_API_KEY="sk-test",
            GEMINI_API_KEY="gemini-test",
        )
        assert s.OPENAI_API_KEY == "sk-test"
        assert s.GEMINI_API_KEY == "gemini-test"

    def test_reddit_user_agent(self):
        s = make_settings()
        assert s.REDDIT_USER_AGENT == "SocialSentimentPricing/1.0"


# =====================================================================
# MNEE Payment Defaults
# =====================================================================


class TestMNEEDefaults:
    def test_mnee_api_key_empty(self):
        s = make_settings()
        assert s.MNEE_API_KEY == ""

    def test_mnee_environment(self):
        s = make_settings()
        assert s.MNEE_ENVIRONMENT == "sandbox"

    def test_mnee_override(self):
        s = make_settings(MNEE_ENVIRONMENT="production", MNEE_API_KEY="live_key")
        assert s.MNEE_ENVIRONMENT == "production"
        assert s.MNEE_API_KEY == "live_key"


# =====================================================================
# Extra Fields Ignored
# =====================================================================


class TestExtraIgnored:
    def test_extra_fields_ignored(self):
        s = make_settings(NONEXISTENT_FIELD="should_be_ignored")
        assert not hasattr(s, "NONEXISTENT_FIELD")


# =====================================================================
# Celery limits (BUG-008, 2026-12-11)
# =====================================================================


class TestCeleryLimits:
    """The limits workers/celery_app.py reads; before BUG-008 it used os.getenv for them."""

    def test_defaults_match_the_old_getenv_fallbacks(self):
        s = make_settings()
        assert (s.CELERY_TASK_TIME_LIMIT, s.CELERY_TASK_SOFT_TIME_LIMIT, s.CELERY_VISIBILITY_TIMEOUT) == (
            300,
            270,
            43200,
        )

    def test_defaults_keep_visibility_above_hard_above_soft(self):
        s = make_settings()
        assert s.CELERY_VISIBILITY_TIMEOUT > s.CELERY_TASK_TIME_LIMIT > s.CELERY_TASK_SOFT_TIME_LIMIT

    def test_read_from_the_environment_and_an_empty_value_keeps_the_default(self):
        Settings = _get_settings_class()
        env = {
            **_env_without_settings_vars(Settings),
            "CELERY_TASK_TIME_LIMIT": "600",
            "CELERY_TASK_SOFT_TIME_LIMIT": "",
        }
        with patch.dict(os.environ, env, clear=True):
            s = Settings(**REQUIRED_ENV, _env_file=None)
        assert s.CELERY_TASK_TIME_LIMIT == 600
        assert s.CELERY_TASK_SOFT_TIME_LIMIT == 270
