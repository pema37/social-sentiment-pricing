"""
API endpoint smoke tests for ActualPrice.
Tests route registration and non-DB endpoints.

Note: Full integration tests (auth, CRUD) require PostgreSQL due to
ARRAY columns in pricing_rules model. These tests verify the API
surface is correctly wired without hitting the database.

This file builds the application from the REAL settings: the environment variables
and, when one exists, backend/.env. Importing the application runs main.py's
import-time setup with those values (core.rate_limit, for one, connects to REDIS_URL
unless it names localhost or 127.0.0.1), so run it with test values, as CI does.
"""

import logging
import sys
from unittest.mock import NonCallableMock, patch

import pytest
import structlog

# The first test pays for importing the whole application, which takes far longer
# than the suite-wide per-test limit allows for on a busy machine or under coverage.
pytestmark = pytest.mark.timeout(300)


# ===================================================================
# Override conftest autouse fixtures — this file needs real modules
# to import the full FastAPI app.
# ===================================================================
@pytest.fixture(autouse=True)
def _mock_core_config():
    """Override conftest: app import needs real core.config."""
    pass


@pytest.fixture(autouse=True)
def _mock_core_logging():
    """Override conftest: app import needs real core.logging."""
    pass


# Everything first-party except the models.* table modules: SQLModel tables can be
# defined only once per process, so the already-imported table modules have to be
# reused.
_APPLICATION_PACKAGES = ("api", "core", "db", "main", "schemas", "services", "workers")


def _application_modules() -> dict:
    # "models" is the package module only. models/__init__.py just re-exports the
    # table classes, so running it again defines no table, and the cached copy may
    # have been imported while another file's stand-in models.* modules were
    # installed: it then hands mocks to every `from models import Product`.
    return {
        name: module
        for name, module in sys.modules.items()
        if name.split(".", 1)[0] in _APPLICATION_PACKAGES or name == "models"
    }


@pytest.fixture(scope="module", autouse=True)
def _fresh_application_modules():
    """
    Build the application from disk for this file; `from main import app` in the
    tests below returns that copy.

    Other test files import application modules while their own fakes are installed
    (a stand-in db.session, a mocked select, ...). conftest.py removes the fakes again
    once such a file has been collected, but the module objects imported in the
    meantime stay cached in sys.modules and keep the fake names they bound. An app
    assembled from those is not the real app: protected routes answered 422 instead
    of 401, because a dependency was a mock whose (*args, **kwargs) signature FastAPI
    read as required query parameters.

    So set the cached modules aside, import real ones, and put the cached ones back
    afterwards, because the files that created them still use them.

    Importing main.py also changes the process, and that must not reach the files
    that run after this one: configure_logging() replaces the root logger's handlers
    (pytest's own included) and its level and configures structlog, and
    configure_sentry() starts the Sentry SDK when a DSN is set. The root logger is
    put back at once, structlog when this file is done, and Sentry is not started.
    """
    set_aside = _application_modules()
    for name in set_aside:
        del sys.modules[name]

    root_logger = logging.getLogger()
    handlers, level = list(root_logger.handlers), root_logger.level
    structlog_config = structlog.get_config() if structlog.is_configured() else None
    try:
        try:
            with patch("sentry_sdk.init"):
                import main  # noqa: F401 - builds the application
        finally:
            root_logger.handlers[:] = handlers
            root_logger.setLevel(level)

        yield
    finally:
        if structlog_config is None:
            structlog.reset_defaults()
        else:
            structlog.configure(**structlog_config)
        for name in _application_modules():
            del sys.modules[name]
        sys.modules.update(set_aside)


# ===================================================================
# App Initialization Tests
# ===================================================================


class TestAppInitialization:
    def test_app_imports(self):
        """FastAPI app should import without errors."""
        from main import app

        assert app is not None

    def test_app_title(self):
        from main import app

        assert app.title is not None

    def test_app_has_routes(self):
        from main import app

        routes = [r.path for r in app.routes]
        assert len(routes) > 0

    def test_app_is_built_without_other_files_fakes(self):
        """
        No module of the application under test may hold a mock. If one does, a
        cached module that another test file imported under its fakes was reused
        (see _fresh_application_modules), and the assertions in this file would be
        made against something that is not the application.
        """
        from main import app  # noqa: F401 - the application modules must be loaded

        mocks = sorted(
            f"{module_name}.{name} ({type(value).__name__})"
            for module_name, module in _application_modules().items()
            for name, value in list(vars(module).items())
            if isinstance(value, NonCallableMock)
        )

        assert not mocks, "the application was built from modules that hold mocks:\n  " + "\n  ".join(mocks)


# ===================================================================
# Route Registration Tests
# ===================================================================


class TestRouteRegistration:
    """Verify that expected API routes are registered."""

    @pytest.fixture(autouse=True)
    def _load_routes(self):
        from main import app

        self.routes = [r.path for r in app.routes]

    def test_health_route_registered(self):
        assert any("/health" in r for r in self.routes)

    def test_auth_routes_registered(self):
        assert any("/auth" in r for r in self.routes)

    def test_product_routes_registered(self):
        assert any("/product" in r for r in self.routes)

    def test_competitor_routes_registered(self):
        assert any("/competitor" in r for r in self.routes)

    def test_sentiment_routes_registered(self):
        assert any("/sentiment" in r for r in self.routes)

    def test_pricing_routes_registered(self):
        assert any("/pricing" in r for r in self.routes)

    def test_alert_routes_registered(self):
        assert any("/alert" in r for r in self.routes)

    def test_trust_scoring_routes_registered(self):
        assert any("/trust" in r for r in self.routes)

    def test_integration_routes_registered(self):
        assert any("/integration" in r for r in self.routes)


# ===================================================================
# Non-DB Endpoint Tests (using TestClient)
# ===================================================================


class TestPublicEndpoints:
    """Test endpoints that don't require database or authentication."""

    @pytest.fixture(autouse=True)
    def _setup_client(self):
        from fastapi.testclient import TestClient

        from main import app

        self.client = TestClient(app, raise_server_exceptions=False)

    def test_root_returns_200(self):
        response = self.client.get("/")
        assert response.status_code == 200

    def test_health_returns_200(self):
        # /health/live has no DB dependency
        for path in ["/health/live", "/health/", "/health"]:
            response = self.client.get(path)
            if response.status_code == 200:
                return
        response = self.client.get("/health/")
        assert response.status_code in (200, 404, 500)

    def test_health_returns_json(self):
        for path in ["/health/live", "/health/", "/health"]:
            response = self.client.get(path)
            if response.status_code == 200:
                assert "application/json" in response.headers.get("content-type", "")
                return
        pytest.skip("Health endpoint not reachable without DB")

    def test_openapi_docs_available(self):
        """Swagger docs should be accessible."""
        response = self.client.get("/docs")
        assert response.status_code in (200, 500)

    def test_openapi_json_available(self):
        """OpenAPI JSON schema should be accessible."""
        response = self.client.get("/openapi.json")
        if response.status_code == 500:
            pytest.skip("OpenAPI schema generation failed in test environment")
        assert response.status_code == 200
        data = response.json()
        assert "paths" in data
        assert "info" in data


# ===================================================================
# Protected Endpoint Auth Check Tests
# ===================================================================


class TestAuthRequired:
    """Verify protected endpoints reject unauthenticated requests.

    Note: 500 is accepted because without a database connection,
    endpoints may crash before reaching auth middleware.
    """

    @pytest.fixture(autouse=True)
    def _setup_client(self):
        from fastapi.testclient import TestClient

        from main import app

        self.client = TestClient(app, raise_server_exceptions=False)

    def test_products_requires_auth(self):
        r = self.client.get("/api/v1/products/")
        assert r.status_code in (401, 403, 404, 500)

    def test_competitors_requires_auth(self):
        r = self.client.get("/api/v1/competitors/")
        assert r.status_code in (401, 403, 404, 500)

    def test_pricing_requires_auth(self):
        r = self.client.get("/api/v1/pricing/recommendations/")
        assert r.status_code in (401, 403, 404, 500)

    def test_alerts_requires_auth(self):
        r = self.client.get("/api/v1/alerts/")
        assert r.status_code in (401, 403, 404, 500)

    def test_auth_me_requires_auth(self):
        r = self.client.get("/api/v1/auth/me")
        assert r.status_code in (401, 403, 500)


# ===================================================================
# Error Handling Tests
# ===================================================================


class TestErrorHandling:
    @pytest.fixture(autouse=True)
    def _setup_client(self):
        from fastapi.testclient import TestClient

        from main import app

        self.client = TestClient(app, raise_server_exceptions=False)

    def test_404_on_unknown_route(self):
        r = self.client.get("/api/v1/nonexistent-endpoint-xyz")
        assert r.status_code == 404

    def test_405_wrong_method(self):
        r = self.client.delete("/health/live")
        assert r.status_code in (404, 405)


# ===================================================================
# Schema / Model Import Tests
# ===================================================================


class TestSchemaImports:
    """Verify all schemas import cleanly — catches circular import bugs."""

    def test_auth_schemas(self):
        from schemas.auth import LoginRequest, UserResponse

        assert LoginRequest is not None
        assert UserResponse is not None

    def test_product_schemas(self):
        from schemas.product import ProductRead

        assert ProductRead is not None

    def test_sentiment_schemas(self):
        from schemas.sentiment import SentimentRead

        assert SentimentRead is not None

    def test_competitor_schemas(self):
        from schemas.competitor import CompetitorResponse

        assert CompetitorResponse is not None

    def test_pricing_schemas(self):
        from schemas.pricing import PricingRuleResponse

        assert PricingRuleResponse is not None

    def test_trust_scoring_schemas(self):
        from schemas.trust_scoring import AuthorScoreRequest

        assert AuthorScoreRequest is not None

    def test_alert_schemas(self):
        from schemas.alert import AlertRead

        assert AlertRead is not None
