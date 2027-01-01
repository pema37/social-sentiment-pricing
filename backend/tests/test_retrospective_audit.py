"""
Tests for RetrospectiveAuditService

Covers:
  - Empty state (no products, no competitor data)
  - Single product with overpriced days
  - Single product with underpriced days
  - Mixed overpriced/underpriced/aligned
  - Summary aggregation math
  - Forward-fill logic for missing price days
"""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from schemas.retrospective_audit import AuditRequest
from services.audit_persistence_service import AuditPersistenceService
from services.retrospective_audit_service import (
    RetrospectiveAuditService,
)

# ── Helpers ───────────────────────────────────────────────────


def _make_product(**overrides):
    """Create a mock Product."""
    defaults = {
        "id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "name": "Test Widget",
        "sku": "WIDGET-001",
        "category": "gadgets",
        "current_price": Decimal("49.99"),
        "base_price": Decimal("39.99"),
        "is_active": True,
        "auto_pricing_enabled": False,
        "sentiment_multiplier": Decimal("0.2"),
    }
    defaults.update(overrides)
    mock = MagicMock()
    for k, v in defaults.items():
        setattr(mock, k, v)
    return mock


def _make_comp_product(product_id, competitor_id, current_price=Decimal("45.00"), **overrides):
    """Create a mock CompetitorProduct."""
    defaults = {
        "id": uuid.uuid4(),
        "product_id": product_id,
        "competitor_id": competitor_id,
        "competitor_product_name": "Competitor Widget",
        "competitor_product_url": "https://competitor.com/widget",
        "current_price": current_price,
        "is_active": True,
    }
    defaults.update(overrides)
    mock = MagicMock()
    for k, v in defaults.items():
        setattr(mock, k, v)
    return mock


# ── Tests ─────────────────────────────────────────────────────


class TestForwardFill:
    """Test the static forward-fill utility."""

    def test_fills_gaps(self):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = datetime(2026, 1, 5, tzinfo=UTC)
        sparse = {
            "2026-01-01": Decimal("10.00"),
            "2026-01-03": Decimal("12.00"),
        }
        filled = RetrospectiveAuditService._forward_fill_prices(sparse, start, end)
        assert filled["2026-01-01"] == Decimal("10.00")
        assert filled["2026-01-02"] == Decimal("10.00")  # forward-filled
        assert filled["2026-01-03"] == Decimal("12.00")
        assert filled["2026-01-04"] == Decimal("12.00")  # forward-filled
        assert filled["2026-01-05"] == Decimal("12.00")  # forward-filled

    def test_empty_returns_empty(self):
        start = datetime(2026, 1, 1, tzinfo=UTC)
        end = datetime(2026, 1, 3, tzinfo=UTC)
        filled = RetrospectiveAuditService._forward_fill_prices({}, start, end)
        assert filled == {}


class TestBuildSummary:
    """Test summary aggregation from SKU results."""

    def test_empty_sku_results(self):
        service = RetrospectiveAuditService.__new__(RetrospectiveAuditService)
        now = datetime.now(UTC)
        start = now - timedelta(days=90)

        summary = service._build_summary(
            sku_results=[],
            lookback_days=90,
            period_start=start,
            period_end=now,
        )
        assert summary.total_products_analyzed == 0
        assert summary.total_estimated_impact == Decimal("0")
        assert summary.monthly_projected_loss == Decimal("0")

    def test_single_sku_projection(self):
        service = RetrospectiveAuditService.__new__(RetrospectiveAuditService)
        now = datetime.now(UTC)
        start = now - timedelta(days=90)

        # Mock a SKU result with $900 total impact over 90 days
        sku = MagicMock()
        sku.product_name = "Widget A"
        sku.estimated_lost_revenue = Decimal("600.00")
        sku.estimated_missed_margin = Decimal("300.00")
        sku.total_estimated_impact = Decimal("900.00")
        sku.days_overpriced = 45
        sku.days_underpriced = 20
        sku.avg_overpriced_gap_percent = Decimal("8.50")

        summary = service._build_summary(
            sku_results=[sku],
            lookback_days=90,
            period_start=start,
            period_end=now,
        )

        assert summary.total_products_analyzed == 1
        assert summary.total_estimated_impact == Decimal("900.00")
        assert summary.total_lost_revenue == Decimal("600.00")
        assert summary.total_missed_margin == Decimal("300.00")

        # Monthly: 900 / 90 * 30 = 300
        assert summary.monthly_projected_loss == Decimal("300.00")
        # Annual: 900 / 90 * 365 = 3650
        assert summary.annual_projected_loss == Decimal("3650.00")
        assert summary.top_loss_products == ["Widget A"]


class TestTheSalesAnAuditAssumes:
    """BUG-738: an audit does not look at the product's sales, and every amount in it named none."""

    @staticmethod
    async def _audit(products: int, **asked):
        service = RetrospectiveAuditService(MagicMock(), str(uuid.uuid4()))
        service._get_auditable_products = AsyncMock(return_value=[_make_product() for _ in range(products)])
        service._audit_single_product = AsyncMock(return_value=None)
        audit = await service.generate_audit(AuditRequest(**asked))
        return audit, [call.kwargs["estimated_daily_units"] for call in service._audit_single_product.await_args_list]

    @pytest.mark.parametrize(("asked", "assumed"), [({}, 5), ({"estimated_daily_units": 2}, 2)])
    async def test_are_the_ones_its_summary_names(self, asked, assumed):
        audit, used = await self._audit(2, **asked)

        assert used == [assumed, assumed]
        assert audit.summary.assumed_daily_units == assumed
        assert "does not use your real sales" in audit.methodology

    async def test_are_named_without_a_product_too(self):
        audit, _used = await self._audit(0)

        assert audit.summary.assumed_daily_units == 5

    @pytest.mark.parametrize(("stored", "assumed"), [({}, 5), ({"assumed_daily_units": 2}, 2)])
    async def test_are_named_for_an_audit_stored_before_it_said_so(self, stored, assumed):
        audit, _used = await self._audit(0)
        summary = audit.summary.model_dump(mode="json")
        del summary["assumed_daily_units"]
        record = SimpleNamespace(
            id=audit.id,
            user_id=audit.user_id,
            created_at=audit.created_at,
            summary_json={**summary, **stored},
            sku_results_json=[],
            methodology="",
        )

        assert AuditPersistenceService._record_to_response(record).summary.assumed_daily_units == assumed


class TestTheAmountsOfADay:
    """One day at `price`, while the competitors' average is 100.00 and the audit assumes 5 sales a day."""

    @pytest.mark.parametrize(
        ("price", "lost", "missed"),
        [
            ("102.00", "0", "0"),  # up to 2% counts as none
            ("110.00", "82.50", "0"),  # 10% above: 15% of 5 sales at 110.00
            ("300.00", "1500.00", "0"),  # 200% above: all 5 sales, and not 15 of them (BUG-740)
            ("80.00", "0", "100.00"),  # 5 sales, each 20.00 below the average
        ],
    )
    async def test_come_from_the_assumed_sales_and_never_from_more(self, monkeypatch, price, lost, missed):
        product = _make_product(current_price=Decimal(price))
        rival = _make_comp_product(product.id, uuid.uuid4(), current_price=Decimal("100.00"))
        names = MagicMock()
        names.all.return_value = [SimpleNamespace(id=rival.competitor_id, name="Rival")]
        service = RetrospectiveAuditService(MagicMock(execute=AsyncMock(side_effect=[MagicMock(), names])), "")
        service._get_daily_competitor_prices = AsyncMock(return_value={"2026-12-01": Decimal("100.00")})
        service._get_merchant_daily_prices = AsyncMock(return_value={"2026-12-01": Decimal(price)})
        monkeypatch.setattr("services.retrospective_audit_service.comparable_prices", AsyncMock(return_value=[rival]))

        audit = await service._audit_single_product(product, datetime.now(UTC), datetime.now(UTC), 5)

        assert (audit.estimated_lost_revenue, audit.estimated_missed_margin) == (Decimal(lost), Decimal(missed))
