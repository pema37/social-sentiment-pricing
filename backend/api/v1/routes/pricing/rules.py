# backend/api/v1/routes/pricing/rules.py
"""
Pricing Rules CRUD endpoints.

Provides endpoints for creating, reading, updating, and deleting
pricing rules that drive automatic price recommendations.

Best Practices Applied:
- Consistent paginated response structure across all list endpoints
- Proper HTTP status codes (201 for create, 204 for delete)
- Authorization checks on every request
- Rate limiting on write operations
"""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import func, select, update

from core.deps import get_current_user
from core.rate_limit import LIST_RATE_LIMIT, WRITE_RATE_LIMIT, limiter
from db.session import get_session
from models.competitor import Competitor
from models.price_recommendation import PriceRecommendation
from models.pricing_rule import PricingRule
from models.product import Product
from models.recommendation_outcome import RecommendationOutcome
from models.user import User
from schemas.common import PaginatedResponse
from schemas.pricing import (
    PricingRuleCreate,
    PricingRuleResponse,
    PricingRuleUpdate,
)
from services.pricing.rule_checks import CHECKED_TOGETHER, rule_problem
from services.pricing.rule_evaluator import in_force

router = APIRouter()

# A rule applies to a product when one of these does (PricingRule.applies_to_product).
_SCOPES = ("product_id", "applies_to_all_products", "applies_to_products", "applies_to_categories")
# Products per query: PostgreSQL takes 32,767 parameters in one.
_PRODUCTS_PER_QUERY = 1000


async def _require_own(
    db: AsyncSession,
    user_id: UUID,
    *,
    product_id: UUID | None = None,
    product_ids: list[str] | None = None,
    competitor_id: UUID | None = None,
) -> None:
    """404 for a product or a competitor that is not the merchant's. product_ids: the rule's list."""
    wanted = [UUID(pid) for pid in product_ids or []]
    if product_id:
        wanted.append(product_id)
    own: set[UUID] = set()
    for start in range(0, len(wanted), _PRODUCTS_PER_QUERY):
        part = wanted[start : start + _PRODUCTS_PER_QUERY]
        result = await db.execute(select(Product.id).where(Product.user_id == user_id, Product.id.in_(part)))
        own.update(result.scalars().all())
    if product_id and product_id not in own:
        raise HTTPException(status_code=404, detail="Product not found")
    for pid in product_ids or []:
        if UUID(pid) not in own:
            raise HTTPException(status_code=404, detail=f"Product {pid} not found")

    if competitor_id:
        competitor = await db.get(Competitor, competitor_id)
        if not competitor or competitor.user_id != user_id:
            raise HTTPException(status_code=404, detail="Competitor not found")


def _as_it_works(rule: PricingRule) -> PricingRuleResponse:
    """The rule as the engine reads it, which for one saved before 2026-12-24 is not as it is stored (in_force)."""
    return PricingRuleResponse.model_validate(rule).model_copy(update=in_force(rule))


# ═══════════════════════════════════════════════════════════════════════════════
# CREATE
# ═══════════════════════════════════════════════════════════════════════════════


@router.post("/rules", response_model=PricingRuleResponse, status_code=status.HTTP_201_CREATED)
@limiter.limit(WRITE_RATE_LIMIT)
async def create_rule(
    request: Request,
    data: PricingRuleCreate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Create a new pricing rule.

    - Returns 404 for a product or a competitor that is not the merchant's
    - Returns 422 with the reason when the values cannot work together
    """
    values = data.model_dump()

    if not any(values[scope] for scope in _SCOPES):
        raise HTTPException(status_code=400, detail="Must specify product scope")
    problem = rule_problem(values)
    if problem:
        raise HTTPException(status_code=422, detail=problem)
    await _require_own(
        db,
        current_user.id,
        product_id=data.product_id,
        product_ids=data.applies_to_products,
        competitor_id=data.competitor_id,
    )

    # Create rule
    rule = PricingRule(user_id=current_user.id, **values)
    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return rule


# ═══════════════════════════════════════════════════════════════════════════════
# READ (LIST) - PAGINATED
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("/rules", response_model=PaginatedResponse[PricingRuleResponse])
@limiter.limit(LIST_RATE_LIMIT)
async def list_rules(
    request: Request,
    product_id: UUID | None = Query(default=None, description="Filter by product ID"),
    is_active: bool | None = Query(default=None, description="Filter by active status"),
    page: int = Query(default=1, ge=1, le=1_000_000, description="Page number (1-indexed)"),
    page_size: int = Query(default=20, ge=1, le=100, description="Items per page"),
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    List pricing rules with pagination and optional filters.

    Returns a consistent paginated response structure:
    {
        "items": [...],
        "total": 42,
        "page": 1,
        "page_size": 20,
        "total_pages": 3
    }

    Filters:
    - product_id: Only return rules for a specific product
    - is_active: Only return active (true) or inactive (false) rules

    Sorting: By priority descending (higher priority first)
    """
    # Build base query with user filter (security: only show user's rules)
    base_stmt = select(PricingRule).where(PricingRule.user_id == current_user.id)

    # Apply optional filters
    if product_id:
        base_stmt = base_stmt.where(PricingRule.product_id == product_id)
    if is_active is not None:
        base_stmt = base_stmt.where(PricingRule.is_active == is_active)

    # Get total count for pagination metadata
    count_stmt = select(func.count()).select_from(base_stmt.subquery())
    count_result = await db.execute(count_stmt)
    total = count_result.scalar() or 0

    # Calculate pagination
    total_pages = (total + page_size - 1) // page_size if total > 0 else 1
    offset = (page - 1) * page_size

    # Get paginated items, sorted by priority (descending)
    items_stmt = (
        base_stmt.order_by(PricingRule.priority.desc(), PricingRule.created_at.desc(), PricingRule.id)
        .offset(offset)
        .limit(page_size)
    )
    result = await db.execute(items_stmt)
    rules = list(result.scalars().all())

    return PaginatedResponse(
        items=[_as_it_works(rule) for rule in rules],
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
    )


# ═══════════════════════════════════════════════════════════════════════════════
# READ (SINGLE)
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("/rules/{rule_id}", response_model=PricingRuleResponse)
async def get_rule(
    request: Request,
    rule_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Get a specific pricing rule by ID.

    - Returns 404 if rule doesn't exist or doesn't belong to user
    """
    rule = await db.get(PricingRule, rule_id)
    if not rule or rule.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Rule not found")
    return _as_it_works(rule)


# ═══════════════════════════════════════════════════════════════════════════════
# UPDATE (PARTIAL)
# ═══════════════════════════════════════════════════════════════════════════════


@router.patch("/rules/{rule_id}", response_model=PricingRuleResponse)
@limiter.limit(WRITE_RATE_LIMIT)
async def update_rule(
    request: Request,
    rule_id: UUID,
    data: PricingRuleUpdate,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Update a pricing rule (partial update).

    - Only updates fields provided in the request body; null empties an optional one
    - Automatically updates the updated_at timestamp
    - Returns 404 if rule doesn't exist or doesn't belong to user, or for a product or a competitor
      new on the rule that is not the merchant's
    - Returns 422 with the reason when the values cannot work together, 400 without a product scope.
      A rule stored with such values, or for no product, can be renamed or switched off, not switched
      on. A single value stored out of the range the API takes today is not looked at
    """
    # Locked, so that two edits at once cannot each find the other's half of a pair as it was, and
    # leave a minimum price above the maximum.
    rule = await db.get(PricingRule, rule_id, with_for_update=True)
    if not rule or rule.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Rule not found")

    # What the rule did until now, for one saved before 2026-12-24: once updated_at changes, the
    # stored values count.
    for key, value in in_force(rule).items():
        setattr(rule, key, value)

    # Only update fields that were actually provided
    update_data = data.model_dump(exclude_unset=True)
    changed = {key: value for key, value in update_data.items() if value != getattr(rule, key)}

    switched_on = bool(changed.get("is_active"))
    if (switched_on or any(scope in changed for scope in _SCOPES)) and not any(
        update_data.get(scope, getattr(rule, scope)) for scope in _SCOPES
    ):
        raise HTTPException(status_code=400, detail="Must specify product scope")
    if switched_on or any(name in changed for name in CHECKED_TOGETHER):
        values = {name: update_data.get(name, getattr(rule, name)) for name in CHECKED_TOGETHER}
        if not changed.keys() & {"time_start", "time_end"}:
            # One hour alone, stored before both were asked for: the engine does not look at it, and
            # neither the form nor the switch in the list has the hours to repair it.
            values.update(time_start=None, time_end=None)
        problem = rule_problem(values)
        if problem:
            raise HTTPException(status_code=422, detail=problem)
    # Only what is new on the rule: a product deleted since does not block an edit.
    before = set(rule.applies_to_products or [])
    await _require_own(
        db,
        current_user.id,
        product_id=changed.get("product_id"),
        product_ids=[pid for pid in changed.get("applies_to_products") or [] if pid not in before],
        competitor_id=changed.get("competitor_id"),
    )

    for key, value in update_data.items():
        setattr(rule, key, value)

    # Update timestamp
    rule.updated_at = datetime.now(UTC)

    db.add(rule)
    await db.commit()
    await db.refresh(rule)
    return rule


# ═══════════════════════════════════════════════════════════════════════════════
# DELETE
# ═══════════════════════════════════════════════════════════════════════════════


@router.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(WRITE_RATE_LIMIT)
async def delete_rule(
    request: Request,
    rule_id: UUID,
    db: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    Delete a pricing rule. The recommendations it made and their outcomes stay, without the rule
    (an outcome keeps the rule's type).

    - Returns 404 if rule doesn't exist or doesn't belong to user
    - Returns 204 No Content on success
    """
    # Locked, so that no recommendation can name the rule between the updates and the delete.
    rule = await db.get(PricingRule, rule_id, with_for_update=True)
    if not rule or rule.user_id != current_user.id:
        raise HTTPException(status_code=404, detail="Rule not found")

    # Both columns are foreign keys without ON DELETE: PostgreSQL refuses to delete a rule that
    # is still named, and every rule that ever triggered is.
    await db.execute(
        update(PriceRecommendation)
        .where(PriceRecommendation.triggered_rule_id == rule_id)
        .values(triggered_rule_id=None)
    )
    await db.execute(update(RecommendationOutcome).where(RecommendationOutcome.rule_id == rule_id).values(rule_id=None))
    await db.delete(rule)
    await db.commit()
    return None
