# backend/core/config.py
from pathlib import Path

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).parent.parent
ENV_FILE = BACKEND_DIR / ".env"


class Settings(BaseSettings):
    # ===================
    # Application
    # ===================
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,
        hide_input_in_errors=True,  # the message about a missing variable would print the others
    )
    APP_NAME: str = "Social Sentiment Pricing API"
    APP_VERSION: str = "0.1.0"
    DEBUG: bool = False
    ENVIRONMENT: str = "development"  # development, staging, production

    # ===================
    # Database
    # ===================
    DATABASE_URL: str

    # ===================
    # URLs
    # ===================
    BACKEND_URL: str = "http://localhost:8000"
    FRONTEND_URL: str = "http://localhost:3000"

    # ===================
    # Security / JWT
    # ===================
    JWT_SECRET_KEY: str
    ALGORITHM: str = "HS256"

    @model_validator(mode="after")
    def _validate_jwt_secret_entropy(self) -> "Settings":
        """Reject weak JWT secrets at startup — minimum 32 characters required."""
        if len(self.JWT_SECRET_KEY) < 32:
            raise ValueError(
                f"JWT_SECRET_KEY too short ({len(self.JWT_SECRET_KEY)} chars). "
                "Minimum 32 characters required to prevent token forgery."
            )
        return self

    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    RESET_TOKEN_EXPIRE_MINUTES: int = 30
    ENCRYPTION_KEY: str  # Required — no default. Missing key = startup crash (intentional).

    @field_validator("ENCRYPTION_KEY", mode="before")
    @classmethod
    def _validate_encryption_key(cls, v: str) -> str:
        """
        Reject misconfigured keys at settings load time so the error surfaces
        during startup, not on the first OAuth callback in production.

        Valid key format: URL-safe base64-encoded 32-byte Fernet key.
        Generate: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

        Common mistake: secrets.token_hex(32) produces a 64-char hex string —
        that is NOT a valid Fernet key and will fail this check.
        """
        import base64
        import binascii

        if not v:
            raise ValueError(
                "ENCRYPTION_KEY is required.\n"
                "Generate a valid key with:\n"
                '  python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )

        # urlsafe_b64decode is strict about padding — normalise before checking length.
        try:
            padding_needed = (4 - len(v) % 4) % 4
            padded = v.encode() + b"=" * padding_needed
            decoded = base64.urlsafe_b64decode(padded)
        except (binascii.Error, ValueError):
            raise ValueError(
                "ENCRYPTION_KEY is not valid base64url. "
                "Did you use secrets.token_hex()? That produces a hex string — not a Fernet key.\n"
                'Fix: python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )

        if len(decoded) != 32:
            raise ValueError(
                f"ENCRYPTION_KEY decodes to {len(decoded)} bytes — Fernet requires exactly 32.\n"
                "Generate a fresh key:\n"
                '  python -c "from cryptography.fernet import Fernet; '
                'print(Fernet.generate_key().decode())"'
            )

        return v

    # ===================
    # CORS
    # ===================
    CORS_ORIGINS: str = "http://localhost:3000,http://localhost:5173"

    @property
    def cors_origins_list(self) -> list[str]:
        """Parse comma-separated CORS origins into a list."""
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",")]

    # ===================
    # Redis / Celery
    # ===================
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str = "redis://localhost:6379/1"
    # Celery limits in seconds (workers/celery_app.py).
    # Keep CELERY_VISIBILITY_TIMEOUT > CELERY_TASK_TIME_LIMIT > CELERY_TASK_SOFT_TIME_LIMIT.
    CELERY_TASK_TIME_LIMIT: int = 300
    CELERY_TASK_SOFT_TIME_LIMIT: int = 270
    CELERY_VISIBILITY_TIMEOUT: int = 43200

    # ===================
    # Monitoring & Observability
    # ===================
    SENTRY_DSN: str | None = None
    SENTRY_TRACES_SAMPLE_RATE: float = 0.1  # 10% of transactions
    SENTRY_PROFILES_SAMPLE_RATE: float = 0.1
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: str = "json"  # json or console

    # ===================
    # External APIs
    # ===================
    OPENAI_API_KEY: str | None = None
    GEMINI_API_KEY: str | None = None
    YOUCOM_API_KEY: str | None = None

    # Search Providers (Competitor Matching)
    GOOGLE_API_KEY: str | None = None
    GOOGLE_SEARCH_CX: str | None = None
    SERPAPI_KEY: str | None = None

    # Reddit
    REDDIT_CLIENT_ID: str | None = None
    REDDIT_CLIENT_SECRET: str | None = None
    REDDIT_USER_AGENT: str = "SocialSentimentPricing/1.0"

    # Twitter/X (future)
    TWITTER_BEARER_TOKEN: str | None = None

    # ===================
    # E-commerce Integrations
    # ===================
    SHOPIFY_CLIENT_ID: str | None = None
    SHOPIFY_CLIENT_SECRET: str | None = None
    WOOCOMMERCE_CONSUMER_KEY: str | None = None
    WOOCOMMERCE_CONSUMER_SECRET: str | None = None

    # ===================
    # Notifications
    # ===================
    SENDGRID_API_KEY: str | None = None
    SENDGRID_FROM_EMAIL: str | None = None
    SLACK_WEBHOOK_URL: str | None = None

    # ===================
    # Alerting
    # ===================
    ALERT_EMAIL: str | None = None  # Email for critical alerts
    PAGERDUTY_KEY: str | None = None  # PagerDuty integration key

    # ===================
    # CRM
    # ===================
    HUBSPOT_API_KEY: str | None = None

    # ===================
    # Feature Flags
    # ===================
    # Must be explicitly set to True in env; never defaults to True in production.
    DEMO_MODE: bool = False

    # ===================
    # MNEE Payments
    # ===================
    MNEE_API_KEY: str = ""
    MNEE_ENVIRONMENT: str = "sandbox"  # sandbox or production
    MNEE_WEBHOOK_SECRET: str = ""
    SSP_MNEE_WALLET_ADDRESS: str = ""  # Your BSV receiving address
    SSP_ETH_WALLET_ADDRESS: str = ""  # Your ETH receiving address
    WHATSONCHAIN_API_KEY: str = ""  # WhatsOnChain API key for BSV verification
    ETHERSCAN_API_KEY: str = ""  # Etherscan API key for ETH verification


settings = Settings()
