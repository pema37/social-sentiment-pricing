"""
Tests for services.integration.repositories.link_repo

The repository is imported for real and builds real statements against the real
ProductIntegrationLink model. Only the session is a mock, so each test can read
back the SQL the repository sent to it.

PATCHED (2026-11-30): this file used to swap sqlalchemy / sqlmodel /
models.integration for stubs in sys.modules while importing the repository. In a
full run those modules are already loaded, so the "stubs" overwrote the real
sqlmodel.select, AsyncSession and ProductIntegrationLink for every test module
collected afterwards, and no query was ever looked at. The tests below no longer
depend on any of that, and this file no longer replaces anything in those modules.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql.functions import func as sa_func
from sqlmodel.sql.expression import select as sqlmodel_select

import services.integration.repositories.link_repo as link_repo_module
from models.integration import ProductIntegrationLink
from services.integration.repositories.link_repo import LinkRepository, utc_now


@pytest.fixture(autouse=True)
def _real_query_builders(monkeypatch):
    """Hand the repository the genuine select / func / model for every test.

    Other test modules replace ``sqlmodel.select``, ``sqlalchemy.func`` or
    ``models.integration.ProductIntegrationLink`` with mocks at import time and
    never put them back. Depending on collection order link_repo may have bound
    one of those mocks; rebinding the real objects (taken from the modules that
    define them) keeps these tests independent of that.
    """
    genuine = {"select": sqlmodel_select, "func": sa_func, "ProductIntegrationLink": ProductIntegrationLink}
    for name, value in genuine.items():
        # Only names the module really imports: a missing import must stay a NameError.
        if hasattr(link_repo_module, name):
            monkeypatch.setattr(link_repo_module, name, value)


# ═══════════════════════════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════════════════════════


def _result(first=None, rows=(), scalar=None):
    """A stand-in for the Result that AsyncSession.execute() resolves to."""
    result = MagicMock()
    result.scalars.return_value.first.return_value = first
    result.scalars.return_value.all.return_value = list(rows)
    result.scalar.return_value = scalar
    return result


def _make_repo(db=None):
    if db is None:
        db = AsyncMock()
        db.add = MagicMock()  # AsyncSession.add() is synchronous
        db.execute.return_value = _result()  # no rows unless a test says otherwise
    return LinkRepository(db), db


def _make_link(**overrides):
    """A ProductIntegrationLink row that is not attached to any session."""
    values = {
        "product_id": uuid4(),
        "integration_id": uuid4(),
        "external_product_id": "ext-1",
        "external_variant_id": None,
        "sync_enabled": True,
    }
    values.update(overrides)
    return ProductIntegrationLink(**values)


def _executed_sql(db) -> str:
    """The one statement sent to the session, as PostgreSQL with the values inlined."""
    db.execute.assert_awaited_once()
    statement = db.execute.await_args.args[0]
    compiled = statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True})
    return " ".join(str(compiled).split())


def _where_clause(db) -> str:
    """WHERE clause of that statement; a boolean spelled ``col = true`` reads as ``col``."""
    where = _executed_sql(db).split(" WHERE ")[1]
    return where.replace(" = true", "").replace(" IS true", "")


LINKS = "product_integration_links"


# ═══════════════════════════════════════════════════════════════════════════
# Tests
# ═══════════════════════════════════════════════════════════════════════════


class TestInit:
    def test_stores_db(self):
        repo, db = _make_repo()
        assert repo.db is db


class TestUtcNow:
    def test_returns_datetime(self):
        assert isinstance(utc_now(), datetime)


class TestFindByExternalId:
    @pytest.mark.asyncio
    async def test_returns_link(self):
        repo, db = _make_repo()
        link = _make_link(id=uuid4(), external_product_id="ext-1")
        scalars = MagicMock()
        scalars.first.return_value = link
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars
        db.execute = AsyncMock(return_value=result_mock)
        int_id = uuid4()

        result = await repo.find_by_external_id(int_id, "ext-1")
        assert result is link

        sql = _executed_sql(db)
        assert f"{LINKS}.integration_id = '{int_id}'" in sql
        assert f"{LINKS}.external_product_id = 'ext-1'" in sql

    @pytest.mark.asyncio
    async def test_returns_none(self):
        repo, db = _make_repo()
        scalars = MagicMock()
        scalars.first.return_value = None
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars
        db.execute = AsyncMock(return_value=result_mock)

        result = await repo.find_by_external_id(uuid4(), "nope")
        assert result is None

    @pytest.mark.asyncio
    async def test_matches_the_requested_variant(self):
        """A multi-variant product has one link per variant; the lookup must not return a sibling's."""
        repo, db = _make_repo()

        await repo.find_by_external_id(uuid4(), "ext-1", external_variant_id="var-2")

        sql = _executed_sql(db)
        assert f"{LINKS}.external_product_id = 'ext-1'" in sql
        assert f"{LINKS}.external_variant_id = 'var-2'" in sql

    @pytest.mark.asyncio
    async def test_without_variant_matches_only_variantless_link(self):
        repo, db = _make_repo()

        await repo.find_by_external_id(uuid4(), "ext-1")

        assert f"{LINKS}.external_variant_id IS NULL" in _executed_sql(db)


class TestFindByExternalProduct:
    @pytest.mark.asyncio
    async def test_returns_every_link_of_the_product_by_its_variant(self):
        repo, db = _make_repo()
        links = {
            variant: _make_link(external_product_id="ext-1", external_variant_id=variant, sync_enabled=on)
            for variant, on in (("var-1", True), ("var-2", False), (None, True))
        }
        db.execute.return_value = _result(rows=links.values())
        int_id = uuid4()

        assert await repo.find_by_external_product(int_id, "ext-1") == links

        # One query for all of them, those that are off included
        assert _where_clause(db) == f"{LINKS}.integration_id = '{int_id}' AND {LINKS}.external_product_id = 'ext-1'"


class TestFindAnyByExternalProduct:
    @pytest.mark.asyncio
    async def test_returns_link_of_any_variant(self):
        repo, db = _make_repo()
        sibling = _make_link(external_product_id="ext-1", external_variant_id="var-1")
        db.execute.return_value = _result(first=sibling)
        int_id = uuid4()

        result = await repo.find_any_by_external_product(int_id, "ext-1")
        assert result is sibling

        sql = _executed_sql(db)
        assert f"{LINKS}.integration_id = '{int_id}'" in sql
        assert f"{LINKS}.external_product_id = 'ext-1'" in sql
        assert "external_variant_id" not in sql.split(" WHERE ")[1]
        assert sql.endswith("LIMIT 1")

    @pytest.mark.asyncio
    async def test_returns_none_when_product_never_linked(self):
        repo, _db = _make_repo()

        result = await repo.find_any_by_external_product(uuid4(), "ext-1")
        assert result is None


class TestFindActiveByIntegration:
    @pytest.mark.asyncio
    async def test_returns_list(self):
        repo, db = _make_repo()
        links = [_make_link(id=uuid4()), _make_link(id=uuid4())]
        scalars = MagicMock()
        scalars.all.return_value = links
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars
        db.execute = AsyncMock(return_value=result_mock)
        int_id = uuid4()

        result = await repo.find_active_by_integration(int_id)
        assert len(result) == 2

        assert _where_clause(db) == f"{LINKS}.integration_id = '{int_id}' AND {LINKS}.sync_enabled"

    @pytest.mark.asyncio
    async def test_returns_empty_list(self):
        repo, db = _make_repo()
        scalars = MagicMock()
        scalars.all.return_value = []
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars
        db.execute = AsyncMock(return_value=result_mock)

        result = await repo.find_active_by_integration(uuid4())
        assert result == []


class TestCountActive:
    @pytest.mark.asyncio
    async def test_counts_active_links(self):
        repo, db = _make_repo()
        result_mock = MagicMock()
        result_mock.scalar.return_value = 3
        db.execute = AsyncMock(return_value=result_mock)
        int_id = uuid4()

        result = await repo.count_active(int_id)
        assert result == 3

        # Counted by the database, not by loading every link
        assert _executed_sql(db).startswith(f"SELECT count({LINKS}.id)")
        assert _where_clause(db) == f"{LINKS}.integration_id = '{int_id}' AND {LINKS}.sync_enabled"
        result_mock.scalars.assert_not_called()

    @pytest.mark.asyncio
    async def test_zero_when_none(self):
        repo, db = _make_repo()
        result_mock = MagicMock()
        result_mock.scalar.return_value = 0
        db.execute = AsyncMock(return_value=result_mock)

        result = await repo.count_active(uuid4())
        assert result == 0

    @pytest.mark.asyncio
    async def test_zero_when_count_is_null(self):
        repo, db = _make_repo()
        db.execute.return_value = _result(scalar=None)

        result = await repo.count_active(uuid4())
        assert result == 0


class TestCreate:
    @pytest.mark.asyncio
    async def test_creates_link(self):
        repo, db = _make_repo()
        product_id, integration_id = uuid4(), uuid4()

        link = await repo.create(
            product_id=product_id,
            integration_id=integration_id,
            external_product_id="ext-1",
            external_variant_id="var-1",
            external_price=19.99,
            external_compare_at_price=24.99,
        )

        # Added to the session only: the caller commits once per page
        db.add.assert_called_once_with(link)
        db.commit.assert_not_awaited()
        db.refresh.assert_not_awaited()

        assert isinstance(link, ProductIntegrationLink)
        assert link.product_id == product_id
        assert link.integration_id == integration_id
        assert link.external_product_id == "ext-1"
        assert link.external_variant_id == "var-1"
        assert link.external_price == 19.99
        assert link.external_compare_at_price == 24.99
        assert link.sync_enabled is True
        assert link.last_price_pull_at is not None

    @pytest.mark.asyncio
    async def test_creates_with_none_variant(self):
        repo, db = _make_repo()

        link = await repo.create(
            product_id=uuid4(),
            integration_id=uuid4(),
            external_product_id="ext-2",
            external_variant_id=None,
            external_price=None,
            external_compare_at_price=None,
        )
        db.add.assert_called_once_with(link)
        assert link.external_variant_id is None
        assert link.external_price is None

    @pytest.mark.asyncio
    async def test_creates_disabled_link_on_request(self):
        """sync_enabled defaults to True (303.02) but stays the caller's choice."""
        repo, _db = _make_repo()

        link = await repo.create(
            product_id=uuid4(),
            integration_id=uuid4(),
            external_product_id="ext-3",
            external_variant_id=None,
            external_price=None,
            external_compare_at_price=None,
            sync_enabled=False,
        )
        assert link.sync_enabled is False


class TestUpdatePrices:
    @pytest.mark.asyncio
    async def test_updates_prices(self):
        repo, db = _make_repo()
        link = _make_link(
            id=uuid4(),
            external_price=10.0,
            external_compare_at_price=None,
            last_price_pull_at=None,
            updated_at=None,
        )

        returned = await repo.update_prices(link, external_price=15.0, external_compare_at_price=20.0)
        assert returned is link
        assert link.external_price == 15.0
        assert link.external_compare_at_price == 20.0
        assert link.last_price_pull_at is not None
        assert link.updated_at is not None
        db.add.assert_called_once_with(link)
        db.commit.assert_not_awaited()
        db.refresh.assert_not_awaited()


class TestDisableSync:
    @pytest.mark.asyncio
    async def test_disables_sync(self):
        repo, db = _make_repo()
        link = _make_link(id=uuid4(), sync_enabled=True, updated_at=None)

        await repo.disable_sync(link)
        assert link.sync_enabled is False
        assert link.updated_at is not None
        db.add.assert_called_once_with(link)
        db.commit.assert_awaited_once()


class TestDisableMissing:
    @pytest.mark.asyncio
    async def test_disables_missing_links(self):
        repo, db = _make_repo()
        int_id = uuid4()

        link_a = _make_link(
            id=uuid4(), external_product_id="ext-1", external_variant_id=None, sync_enabled=True, updated_at=None
        )
        link_b = _make_link(
            id=uuid4(), external_product_id="ext-2", external_variant_id=None, sync_enabled=True, updated_at=None
        )
        link_c = _make_link(
            id=uuid4(), external_product_id="ext-3", external_variant_id=None, sync_enabled=True, updated_at=None
        )

        scalars = MagicMock()
        scalars.all.return_value = [link_a, link_b, link_c]
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars
        db.execute = AsyncMock(return_value=result_mock)

        # Only ext-1 was seen — ext-2 and ext-3 should be disabled
        # Now uses (external_product_id, external_variant_id) tuples
        count = await repo.disable_missing(int_id, {("ext-1", None)})
        assert count == 2
        assert link_a.sync_enabled is True
        assert link_b.sync_enabled is False
        assert link_c.sync_enabled is False
        assert link_a.updated_at is None
        assert link_b.updated_at is not None
        db.commit.assert_awaited_once()

        # Only links that are still active for this integration are candidates
        assert _where_clause(db) == f"{LINKS}.integration_id = '{int_id}' AND {LINKS}.sync_enabled"

    @pytest.mark.asyncio
    async def test_disables_only_the_removed_variant(self):
        """Blue is still sold, Red was deleted on the platform: only Red's link goes."""
        repo, db = _make_repo()
        red = _make_link(external_product_id="ext-1", external_variant_id="red", updated_at=None)
        blue = _make_link(external_product_id="ext-1", external_variant_id="blue", updated_at=None)
        db.execute.return_value = _result(rows=[red, blue])

        count = await repo.disable_missing(uuid4(), {("ext-1", "blue")})

        assert count == 1
        assert red.sync_enabled is False
        assert blue.sync_enabled is True
        assert db.add.call_args_list == [((red,), {})]
        db.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_zero_when_all_seen(self):
        repo, db = _make_repo()
        link = _make_link(
            id=uuid4(), external_product_id="ext-1", external_variant_id=None, sync_enabled=True, updated_at=None
        )

        scalars = MagicMock()
        scalars.all.return_value = [link]
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars
        db.execute = AsyncMock(return_value=result_mock)

        count = await repo.disable_missing(uuid4(), {("ext-1", None)})
        assert count == 0
        # No commit needed when nothing changed
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_zero_when_no_links(self):
        repo, db = _make_repo()
        scalars = MagicMock()
        scalars.all.return_value = []
        result_mock = MagicMock()
        result_mock.scalars.return_value = scalars
        db.execute = AsyncMock(return_value=result_mock)

        count = await repo.disable_missing(uuid4(), {("ext-1", None)})
        assert count == 0
        db.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_empty_seen_set_disables_nothing(self):
        """No products seen is no evidence that every product is gone: nothing is disabled."""
        repo, db = _make_repo()
        link = _make_link(external_product_id="ext-1", external_variant_id=None, sync_enabled=True, updated_at=None)
        db.execute.return_value = _result(rows=[link])

        count = await repo.disable_missing(uuid4(), set())

        assert count == 0
        assert link.sync_enabled is True
        db.execute.assert_not_awaited()
        db.add.assert_not_called()
        db.commit.assert_not_awaited()
