# backend/api/v1/routes/alerts/crisis_detection.py
"""
AI-powered crisis detection endpoint.

FIX (2026-12-15): a scan asked the model once for every product in crisis, with no bound: a
store with hundreds of products made hundreds of model calls on one request, and nothing
counted the requests. A scan now asks the model for at most AI_SUMMARIES_MAX products, the
most severe first, and each of those is one call of the signed-in user's AI call budget
(core/rate_limit.py). Every other alert carries the non-AI summary, as it does when no
provider answers.

FIX (2026-12-21): the scan's own ai_powered (the AI Powered badge of the alerts page's card)
says whether the model wrote at least one of its summaries. It said whether a provider was
configured, so a scan whose summaries were all written without the model (over
AI_SUMMARIES_MAX, or with the budget spent) still showed the badge.

SECURITY (2026-12-23): the posts reach the model as data, between markers no post can close
(services/prompt_data.py). A post could end its quotation and add instructions of its own to
the prompt, and the merchant would have read the answer as the scan's summary.
"""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import select

from core.deps import get_current_user
from core.rate_limit import grant_ai_calls
from db.session import get_session
from models.product import Product
from models.sentiment import Sentiment
from models.user import User
from services.notification.alert_rules import SENTIMENT_MIN_SAMPLES
from services.prompt_data import as_data

router = APIRouter()

# The most alerts of one scan that the model writes the summary of.
AI_SUMMARIES_MAX = 5

# How alerts are ordered: by severity, then by the size of the drop.
_SEVERITY_ORDER = {"critical": 0, "warning": 1, "watch": 2}


# ═══════════════════════════════════════════════════════════════════════════════
# SCHEMAS
# ═══════════════════════════════════════════════════════════════════════════════


class CrisisAlert(BaseModel):
    """AI-detected sentiment crisis."""

    product_id: UUID
    product_name: str
    severity: str  # "critical", "warning", "watch"
    sentiment_drop: float  # percentage drop
    current_sentiment: float
    previous_sentiment: float
    period_hours: int
    negative_mentions: int
    sample_texts: list[str]
    ai_summary: str
    recommended_actions: list[str]
    ai_powered: bool = True
    too_few_mentions: bool = False  # no verdict: "watch" only, and no crisis counted


class CrisisDetectionResponse(BaseModel):
    """Response from crisis detection."""

    crises_detected: int
    alerts: list[CrisisAlert]
    scan_period_hours: int
    ai_powered: bool


# ═══════════════════════════════════════════════════════════════════════════════
# HELPER FUNCTIONS
# ═══════════════════════════════════════════════════════════════════════════════


def _generate_basic_crisis_summary(name: str, severity: str, drop: float, count: int) -> tuple:
    """Generate basic crisis summary without AI."""
    if severity == "critical":
        summary = f"Critical sentiment crisis detected for {name}. Sentiment dropped {drop * 100:.0f}% with {count} negative mentions."
        actions = [
            "Immediately review negative feedback",
            "Prepare customer communication",
            "Consider pausing marketing campaigns",
            "Alert customer support team",
        ]
    elif severity == "warning":
        summary = f"Warning: {name} is experiencing negative sentiment trend. {count} negative mentions detected."
        actions = [
            "Monitor situation closely",
            "Review recent customer feedback",
            "Prepare response templates",
        ]
    else:
        summary = f"Watch alert for {name}. Minor sentiment decline detected."
        actions = [
            "Continue monitoring",
            "Review recent reviews and mentions",
        ]
    return summary, actions


def _too_few_mentions(name: str, hours: int, recent: int, previous: int) -> tuple:
    """The summary of a product that no level is given for."""
    summary = (
        f"Too few mentions to judge {name}: {recent} in the last {hours} hours, {previous} in the {hours} hours "
        f"before. At least {SENTIMENT_MIN_SAMPLES} in each are needed."
    )
    return summary, [
        "Read the mentions",
        "Scan a longer period, or scan again when there are more mentions",
    ]


async def _generate_crisis_summary(ai_generator, name: str, severity: str, drop: float, texts: list) -> dict:
    """Generate AI-powered crisis summary: services/ai_generator.py's generate_text, Gemini first
    and OpenAI when Gemini fails (BUG-076). Raises when no provider answers, and logs that for
    Sentry (BUG-1042): the scan goes on without the summary."""

    prompt = f"""Analyze this potential PR/sentiment crisis:

Product: {name}
Severity: {severity}
Sentiment Drop: {drop * 100:.1f}%
Sample negative feedback:
{as_data(chr(10).join(f'- "{t}"' for t in texts[:5]))}

Provide:
1. A 2-3 sentence summary of what's happening
2. 3-4 specific recommended actions

Return JSON: {{"summary": "...", "actions": ["...", "..."]}}"""

    system_prompt = "You are a PR crisis management expert. Be specific and actionable."
    result_text, _provider = await ai_generator.generate_text(
        system_prompt,
        prompt,
        temperature=0.5,
        max_tokens=400,
        purpose="alerts.crisis_summary",
    )

    return ai_generator.parse_json_response(result_text)


# ═══════════════════════════════════════════════════════════════════════════════
# ENDPOINT
# ═══════════════════════════════════════════════════════════════════════════════


@router.get("/crisis-detection", response_model=CrisisDetectionResponse)
async def detect_sentiment_crises(
    request: Request,
    hours: int = Query(24, ge=1, le=168, description="Period to analyze"),
    threshold: float = Query(0.2, ge=0.1, le=0.5, description="Sentiment drop threshold"),
    session: AsyncSession = Depends(get_session),
    current_user: User = Depends(get_current_user),
):
    """
    AI-powered sentiment crisis detection.

    Scans all products for significant sentiment drops and provides
    AI-generated analysis of potential PR crises.

    A product with fewer mentions than the scheduled sentiment alert needs, in the period or in
    the one before, is listed without a verdict (too_few_mentions).
    """
    from services.ai_generator import ai_generator, no_ai_answer

    cutoff = datetime.now(UTC) - timedelta(hours=hours)
    previous_cutoff = cutoff - timedelta(hours=hours)

    # Get all user's products
    products_result = await session.execute(select(Product).where(Product.user_id == current_user.id))
    products = products_result.scalars().all()

    if not products:
        return CrisisDetectionResponse(crises_detected=0, alerts=[], scan_period_hours=hours, ai_powered=False)

    product_ids = [p.id for p in products]

    # Batch fetch: all recent sentiments for user's products (1 query instead of N)
    recent_result = await session.execute(
        select(Sentiment).where(Sentiment.product_id.in_(product_ids)).where(Sentiment.analyzed_at >= cutoff)
    )
    recent_by_product: dict[UUID, list] = defaultdict(list)
    for s in recent_result.scalars().all():
        recent_by_product[s.product_id].append(s)

    # Batch fetch: all previous period sentiments (1 query instead of N)
    previous_result = await session.execute(
        select(Sentiment)
        .where(Sentiment.product_id.in_(product_ids))
        .where(Sentiment.analyzed_at >= previous_cutoff)
        .where(Sentiment.analyzed_at < cutoff)
    )
    previous_by_product: dict[UUID, list] = defaultdict(list)
    for s in previous_result.scalars().all():
        previous_by_product[s.product_id].append(s)

    crises = []

    for product in products:
        recent_sentiments = recent_by_product.get(product.id, [])
        previous_sentiments = previous_by_product.get(product.id, [])

        if not recent_sentiments:
            continue

        # Calculate averages
        current_avg = sum(float(s.compound_score) for s in recent_sentiments) / len(recent_sentiments)

        if previous_sentiments:
            previous_avg = sum(float(s.compound_score) for s in previous_sentiments) / len(previous_sentiments)
        else:
            previous_avg = 0.0

        # Check for significant drop
        sentiment_drop = previous_avg - current_avg

        if sentiment_drop >= threshold or current_avg < -0.3:
            # Gather negative mentions
            negative_mentions = [s for s in recent_sentiments if float(s.compound_score) < -0.1]
            sample_texts = [s.raw_text[:200] for s in negative_mentions[:5] if s.raw_text]
            too_few = min(len(recent_sentiments), len(previous_sentiments)) < SENTIMENT_MIN_SAMPLES

            # Determine severity
            if too_few:
                severity = "watch"
            elif sentiment_drop >= 0.4 or current_avg < -0.5:
                severity = "critical"
            elif sentiment_drop >= 0.25 or current_avg < -0.3:
                severity = "warning"
            else:
                severity = "watch"

            # The non-AI summary. The model's replaces it below, for the most severe alerts.
            if too_few:
                summary, actions = _too_few_mentions(
                    product.name, hours, len(recent_sentiments), len(previous_sentiments)
                )
            else:
                summary, actions = _generate_basic_crisis_summary(
                    product.name, severity, sentiment_drop, len(negative_mentions)
                )

            crises.append(
                CrisisAlert(
                    product_id=product.id,
                    product_name=product.name,
                    severity=severity,
                    sentiment_drop=round(sentiment_drop * 100, 1),
                    current_sentiment=round(current_avg, 3),
                    previous_sentiment=round(previous_avg, 3),
                    period_hours=hours,
                    negative_mentions=len(negative_mentions),
                    sample_texts=sample_texts,
                    ai_summary=summary,
                    recommended_actions=actions,
                    ai_powered=False,
                    too_few_mentions=too_few,
                )
            )

    # Sort by severity
    crises.sort(key=lambda x: (_SEVERITY_ORDER.get(x.severity, 3), x.too_few_mentions, -x.sentiment_drop))

    # AI summaries, most severe alerts first: at most AI_SUMMARIES_MAX a scan, and no more
    # than the caller's AI call budget grants. An alert without sample texts has nothing for
    # the model to read, one with too few mentions nothing to judge.
    if ai_generator.is_available():
        to_summarize = [
            index for index, alert in enumerate(crises) if alert.sample_texts and not alert.too_few_mentions
        ][:AI_SUMMARIES_MAX]
        await session.commit()  # the connection goes back to the pool while the model works (BUG-722)
        for index in to_summarize:
            if not grant_ai_calls(current_user.id):
                break
            alert = crises[index]
            try:
                ai_result = await _generate_crisis_summary(
                    ai_generator,
                    alert.product_name,
                    alert.severity,
                    alert.sentiment_drop / 100,
                    alert.sample_texts,
                )
                # Validated: an answer of another shape leaves the alert as it is.
                crises[index] = CrisisAlert.model_validate(
                    {
                        **alert.model_dump(),
                        "ai_summary": ai_result["summary"],
                        "recommended_actions": ai_result["actions"],
                        "ai_powered": True,
                    }
                )
            except Exception as e:
                # No provider answered, or not with what was asked for: the alert keeps its
                # non-AI summary. When nobody answered, the next request would wait as long.
                if no_ai_answer(e):
                    break

    return CrisisDetectionResponse(
        crises_detected=sum(not alert.too_few_mentions for alert in crises),
        alerts=crises,
        scan_period_hours=hours,
        ai_powered=any(alert.ai_powered for alert in crises),
    )
