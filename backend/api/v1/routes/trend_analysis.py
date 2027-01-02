"""
Trend Analysis API Routes

Endpoints for AI-powered trend analysis, pricing opportunities,
risk detection, and market insights.

FIX (2026-12-11, auth-rv-2): a failure answered 500 with the exception's text (the AI
provider's message, SQL from the database), which the frontend shows. It is logged, and the
answer is a fixed text.

FIX (2026-12-15): the four routes that ask the model had no limit, so one account could keep
them running. Each takes one call from the signed-in user's AI budget
(core.rate_limit.charge_ai_call), and answers 429 with Retry-After once it is used up.
/quick-stats asks no model and is not counted.

FIX (2026-12-21): the call is counted by the analyzer, right before it asks the model
(before_model_call), no longer before the analysis starts. An opportunity for a product that
is not the caller's (404) and an analysis of an account without products ask no model, and
they no longer cost a call. A spent budget is still refused before the analysis starts
(check_ai_call_budget, which counts nothing): the analyses read sentiment, mentions, alerts
or competitors, nearly all with no LIMIT, before the call is counted.

FIX (2026-12-23): /opportunity answered 404 with the error's text for every ValueError, so also
for a model answer that did not fit its response: pydantic's error, which quotes the answer.
Only a missing product (ProductNotFoundError) is a 404 now. In the four routes that ask the
model, a result that does not fit the response is a 500 whose log line names the fields that did
not fit, not their content (_result_does_not_fit).

FIX (2026-12-23, BUG-659): /quick-stats answered 500 to every merchant with a product: it asked for
columns the tables do not have. It is services/ai_trend_analysis/quick_stats.py now.

FIX (2026-12-29, BUG-1110): when no AI provider answered (in time), /opportunity and /risks answered
500, as for an error of ours. They answer 503 with AI_UNAVAILABLE, as the other AI routes do.
"""

import logging
from datetime import UTC, datetime
from functools import partial

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from core.deps import get_current_user
from core.rate_limit import charge_ai_call, check_ai_call_budget
from db.session import get_session
from schemas.trend_analysis import (
    AIInsightResponse,
    PricingOpportunityResponse,
    QuickStatsResponse,
    RiskAlertResponse,
    RiskDetectionResponse,
    RiskLevel,
    TrendAnalysisRequest,
    TrendAnalysisResponse,
)
from services.ai_generator import AI_UNAVAILABLE, no_ai_answer
from services.ai_trend_analysis import AITrendAnalyzer
from services.ai_trend_analysis.analyzer import ProductNotFoundError
from services.ai_trend_analysis.quick_stats import QuickStats

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/trend-analysis", tags=["Trend Analysis"])


def _result_does_not_fit(what: str, exc: ValidationError, detail: str) -> HTTPException:
    """
    The 500 for an analysis whose result does not fit the route's response, such as a model
    answer with an object where a text belongs. pydantic's error quotes the answer: the log
    line names the fields only, each once however many entries of a list are wrong. Raise it
    `from None`, or Sentry gets that error as its cause.
    """
    places = [error["loc"] for error in exc.errors(include_input=False)]
    fields = sorted({".".join(part for part in place if isinstance(part, str)) for place in places})
    logger.error("%s: the result does not fit the response (%s)", what, ", ".join(fields))
    return HTTPException(status_code=500, detail=detail)


# ============================================
# MAIN ANALYSIS ENDPOINT
# ============================================


@router.post("/analyze", response_model=TrendAnalysisResponse)
async def run_trend_analysis(
    request: TrendAnalysisRequest,
    db: AsyncSession = Depends(get_session),
    current_user=Depends(get_current_user),
):
    """
    Run comprehensive AI trend analysis.

    Analyzes sentiment data, social mentions, and competitor prices
    to generate predictions, opportunities, and risk alerts.

    - **days**: Number of days to analyze (7-90, default 30)
    - **product_ids**: Optional list of specific products (None = all)
    - **use_model**: AI model to use ('openai' or 'gemini')
    """
    check_ai_call_budget(current_user.id)  # a spent budget: 429 before the reads
    try:
        analyzer = AITrendAnalyzer(db)
        result = await analyzer.analyze(
            user_id=str(current_user.id),
            days=request.days,
            product_ids=request.product_ids,
            use_model=request.use_model,
            before_model_call=partial(charge_ai_call, current_user.id),
        )

        return TrendAnalysisResponse(**result.to_dict())

    except HTTPException:
        raise  # the budget's 429, not the 500 of a failed analysis
    except ValidationError as e:
        what = f"Trend analysis for user {current_user.id}"
        raise _result_does_not_fit(what, e, "Failed to run the trend analysis.") from None
    except Exception as e:
        logger.exception("Trend analysis failed for user %s", current_user.id)
        raise HTTPException(status_code=500, detail="Failed to run the trend analysis.") from e


# ============================================
# PRODUCT OPPORTUNITY ENDPOINT
# ============================================


@router.post("/opportunity/{product_id}", response_model=PricingOpportunityResponse)
async def analyze_product_opportunity(
    product_id: str,
    use_model: str = Query(default="gemini", pattern="^(openai|gemini)$"),
    db: AsyncSession = Depends(get_session),
    current_user=Depends(get_current_user),
):
    """
    Analyze a specific product for pricing opportunities.

    Returns AI-generated pricing recommendation with confidence score,
    expected impact, and reasoning.

    - **product_id**: The product to analyze
    - **use_model**: AI model to use ('openai' or 'gemini')
    """
    check_ai_call_budget(current_user.id)  # a spent budget: 429 before the reads
    try:
        analyzer = AITrendAnalyzer(db)
        result = await analyzer.get_product_opportunity(
            user_id=str(current_user.id),
            product_id=product_id,
            use_model=use_model,
            before_model_call=partial(charge_ai_call, current_user.id),
        )

        return PricingOpportunityResponse(
            opportunity_type=result.opportunity_type,
            product_id=result.product_id,
            product_name=result.product_name,
            current_price=str(result.current_price),
            suggested_price=str(result.suggested_price),
            currency=result.currency,
            expected_impact=result.expected_impact,
            confidence=result.confidence,
            confidence_score=result.confidence_score,
            reasoning=result.reasoning,
            valid_until=result.valid_until,
            triggers=result.triggers,
        )

    except HTTPException:
        raise  # the budget's 429, not the 500 of a failed analysis
    except ProductNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e)) from e
    except ValidationError as e:
        what = f"Opportunity analysis for product {product_id}"
        raise _result_does_not_fit(what, e, "Failed to analyze the product's pricing opportunity.") from None
    except Exception as e:
        logger.exception("Opportunity analysis failed for product %s", product_id)
        if no_ai_answer(e):
            raise HTTPException(status_code=503, detail=AI_UNAVAILABLE) from None
        raise HTTPException(status_code=500, detail="Failed to analyze the product's pricing opportunity.") from e


# ============================================
# RISK DETECTION ENDPOINT
# ============================================


@router.post("/risks", response_model=RiskDetectionResponse)
async def detect_risks(
    use_model: str = Query(default="gemini", pattern="^(openai|gemini)$"),
    db: AsyncSession = Depends(get_session),
    current_user=Depends(get_current_user),
):
    """
    Detect potential risks across all products.

    Analyzes negative mentions, sentiment drops, and competitor activities
    to identify risks that require attention.

    - **use_model**: AI model to use ('openai' or 'gemini')
    """
    check_ai_call_budget(current_user.id)  # a spent budget: 429 before the reads
    try:
        analyzer = AITrendAnalyzer(db)
        risks = await analyzer.detect_risks(
            user_id=str(current_user.id),
            use_model=use_model,
            before_model_call=partial(charge_ai_call, current_user.id),
        )

        # Determine overall risk level
        if not risks:
            overall_level = RiskLevel.LOW
            summary = "No significant risks detected."
        else:
            risk_levels = [r.risk_level for r in risks]
            if RiskLevel.CRITICAL in risk_levels:
                overall_level = RiskLevel.CRITICAL
            elif RiskLevel.HIGH in risk_levels:
                overall_level = RiskLevel.HIGH
            elif RiskLevel.MEDIUM in risk_levels:
                overall_level = RiskLevel.MEDIUM
            else:
                overall_level = RiskLevel.LOW
            summary = f"Found {len(risks)} risk(s) requiring attention."

        return RiskDetectionResponse(
            risks=[
                RiskAlertResponse(
                    risk_level=r.risk_level,
                    risk_type=r.risk_type,
                    title=r.title,
                    description=r.description,
                    affected_products=r.affected_products,
                    recommended_actions=r.recommended_actions,
                    detected_at=r.detected_at,
                    expires_at=r.expires_at,
                )
                for r in risks
            ],
            overall_risk_level=overall_level,
            summary=summary,
            generated_at=datetime.now(UTC),
        )

    except HTTPException:
        raise  # the budget's 429, not the 500 of a failed analysis
    except ValidationError as e:
        what = f"Risk detection for user {current_user.id}"
        raise _result_does_not_fit(what, e, "Failed to detect risks.") from None
    except Exception as e:
        logger.exception("Risk detection failed for user %s", current_user.id)
        if no_ai_answer(e):
            raise HTTPException(status_code=503, detail=AI_UNAVAILABLE) from None
        raise HTTPException(status_code=500, detail="Failed to detect risks.") from e


# ============================================
# INSIGHT GENERATION ENDPOINT
# ============================================


@router.post("/insight", response_model=AIInsightResponse)
async def generate_insight(
    days: int = Query(default=30, ge=7, le=90),
    use_model: str = Query(default="gemini", pattern="^(openai|gemini)$"),
    db: AsyncSession = Depends(get_session),
    current_user=Depends(get_current_user),
):
    """
    Generate a market insight report.

    Creates an AI-generated narrative analysis of market conditions,
    trends, and actionable takeaways.

    - **days**: Number of days to analyze (7-90)
    - **use_model**: AI model to use ('openai' or 'gemini')
    """
    check_ai_call_budget(current_user.id)  # a spent budget: 429 before the reads
    try:
        analyzer = AITrendAnalyzer(db)
        result = await analyzer.generate_insight(
            user_id=str(current_user.id),
            days=days,
            use_model=use_model,
            before_model_call=partial(charge_ai_call, current_user.id),
        )

        return AIInsightResponse(
            title=result.title,
            summary=result.summary,
            detailed_analysis=result.detailed_analysis,
            key_factors=result.key_factors,
            data_points_analyzed=result.data_points_analyzed,
            generated_at=result.generated_at,
            model_used=result.model_used,
        )

    except HTTPException:
        raise  # the budget's 429, not the 500 of a failed analysis
    except ValidationError as e:
        what = f"Insight generation for user {current_user.id}"
        raise _result_does_not_fit(what, e, "Failed to generate the market insight.") from None
    except Exception as e:
        logger.exception("Insight generation failed for user %s", current_user.id)
        raise HTTPException(status_code=500, detail="Failed to generate the market insight.") from e


# ============================================
# QUICK STATS ENDPOINT (No AI call)
# ============================================


@router.get("/quick-stats", response_model=QuickStatsResponse)
async def get_quick_stats(
    db: AsyncSession = Depends(get_session),
    current_user=Depends(get_current_user),
):
    """
    Get quick stats for the trends dashboard.

    Returns real-time metrics without making AI calls.
    Fast endpoint for dashboard loading.
    """
    user_id = current_user.id
    try:
        return QuickStatsResponse(**await QuickStats(db).of(user_id))

    except Exception as e:
        logger.exception("Quick stats failed for user %s", user_id)
        raise HTTPException(status_code=500, detail="Failed to load the trend statistics.") from e
