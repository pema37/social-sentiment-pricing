"""
Visual Pricing Intelligence - Multi-Agent Analysis System

Agents:
1. Scout Agent - Extracts data from competitor screenshots
2. Analyst Agent - Compares products and market positioning
3. Strategist Agent - Recommends optimal pricing strategy

Uses Gemini streaming for real-time "thinking" display.

FIX (2026-12-21, BUG-623): a price that nothing supported was recommended. When the model's
answer could not be read, the Strategist recommended the merchant's own price with a confidence
of 30%. When the screenshot could not be read, the Scout announced "Extracted: None at None", and
two more requests compared the product with nothing, told that the prices differed by "+0.0%".
Now there is no recommendation without a competitor's price and a usable answer, a message says
why, and a step without a result is not announced as complete (services/market_intelligence.py
does the same, BUG-607). The competitor's price is read with services/price_text.py: "29,99 €" was
read as 2999. Prices in two currencies are not compared: the currency is read from the price as
shown ("$24.99 CAD", "AU $24.99", "€29,99") as well as from the model's answer.
"""

import json
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum

from core.logging import get_logger
from services.ai_answer import read_confidence, read_price, read_text, read_texts
from services.ai_trend_analysis.ai_clients import (
    DEFAULT_MODEL,
    ThoughtType,
    ai_clients,
)
from services.price_text import price_alone, price_in_data, price_in_label, prices_in_prose

logger = get_logger(__name__)

RISK_LEVELS = ("low", "medium", "high")

# The JSON at the end of the Strategist's answer: in a fenced block, or on its own.
_JSON_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_BARE_JSON = re.compile(r'\{[^{}]*"recommended_price"[^{}]*\}')

# The currencies a price's text may be in. A sign may stand for several: a "$" alone for any of
# these dollars, a "¥" for a yen or a yuan. A code, or letters before a "$" ("C$", "AU $"), name one.
_DOLLARS = frozenset({"USD", "CAD", "AUD", "NZD", "SGD", "HKD"})
_SIGN_CURRENCIES = {
    "€": frozenset({"EUR"}),
    "£": frozenset({"GBP"}),
    "¥": frozenset({"JPY", "CNY"}),
    "₹": frozenset({"INR"}),
    "₩": frozenset({"KRW"}),
    "₽": frozenset({"RUB"}),
    "₺": frozenset({"TRY"}),
    "₫": frozenset({"VND"}),
    "₴": frozenset({"UAH"}),
    "₪": frozenset({"ILS"}),
    "฿": frozenset({"THB"}),
    "₱": frozenset({"PHP"}),
    "₦": frozenset({"NGN"}),
    "₡": frozenset({"CRC"}),
    "₲": frozenset({"PYG"}),
    "₸": frozenset({"KZT"}),
}
_NAMED_DOLLARS = {
    "US": "USD",
    "U.S.": "USD",
    "C": "CAD",
    "CA": "CAD",
    "CAN": "CAD",
    "A": "AUD",
    "AU": "AUD",
    "NZ": "NZD",
    "S": "SGD",
    "SG": "SGD",
    "HK": "HKD",
    "MX": "MXN",
    "R": "BRL",
    "NT": "TWD",
}
# Codes as services/price_text.py knows them, and a few more.
_CODES = frozenset(
    re.findall(
        "[A-Z]{3}",
        "USD EUR GBP CHF SEK NOK DKK ISK PLN CZK HUF RON BGN TRY UAH RUB JPY CNY KRW INR IDR VND THB PHP MYR"
        " AUD CAD NZD SGD HKD TWD BRL MXN COP CLP ARS PEN ZAR NGN EGP MAD ILS AED SAR QAR KES PKR LKR BDT"
        " BHD IQD JOD KWD LYD OMR TND",
    )
)
_CURRENCY_WORDS = {
    "EURO": frozenset({"EUR"}),
    "EUROS": frozenset({"EUR"}),
    "KR": frozenset({"SEK", "NOK", "DKK", "ISK"}),
    "ZŁ": frozenset({"PLN"}),
    "KČ": frozenset({"CZK"}),
    "FT": frozenset({"HUF"}),
    "LEI": frozenset({"RON"}),
    "RS": frozenset({"INR", "PKR", "LKR", "NPR"}),
}
# A "$" and the word before it, if any: "C$", "U.S.$", "AU $", or "Now $". A chain of letters and dots is tried
# once, from its beginning: before, each letter of a word without a "$" doubled the time, and one of 30 letters
# in the price the model read held up the server for minutes (BUG-671).
_DOLLAR_SIGN = re.compile(r"(?:(?<![^\W\d_])(?<![^\W\d_]\.)([^\W\d_]+(?:\.[^\W\d_]+)*\.?)(\s?))?\$")
_WORD = re.compile(r"[^\W\d_]+")

# A shipping that costs nothing ("$0.00 shipping", "Delivery: 0,00 €"), with the amount it starts
# from or its old price ("... on orders over $35", "... (was $4.99)").
_SHIPPING = r"(?i:shipping|delivery|postage)"
_ZERO = r"(?:[A-Z]{0,3}[$€£] ?)?(?<![\d.,])0+(?:[.,]0+)?(?![.,]?\d)(?: ?(?:[€£]|kr\b|[A-Z]{3}\b))?"
_FREE_SHIPPING = re.compile(
    rf"(?:{_ZERO} ?{_SHIPPING}\b|\b{_SHIPPING}:? ?{_ZERO})"
    r"(?:\D{0,24}\b(?i:was|over|above|of|orders) (?:[A-Z]{0,3}[$€£] ?)?\d[\d.,]*)?"
)
# A minus at the start of a number, before or after its currency: "-5", "-$5.00", "$-5.00".
_MINUS = re.compile(r"\A(\D{0,4}?)[-\u2212] ?")

# What the merchant reads when a step has nothing to show.
SCREENSHOT_NOT_READ = (
    "⚠ No price could be read from the screenshot, so there is nothing to compare your price with. "
    "Please try again, or upload a clearer screenshot that shows the competitor's product and its price."
)
DESCRIPTION_NOT_COMPLETE = "\n\n⚠ The description above is not complete."
COMPARISON_NOT_DONE = "⚠ The comparison could not be completed."
RECOMMENDATION_FAILED = "⚠ No price recommendation: the AI request failed. Please try again."
RECOMMENDATION_UNREADABLE = "⚠ No price recommendation: the AI's answer could not be used. Please try again."


class AgentRole(StrEnum):
    """The three agents in our pricing intelligence system."""

    SCOUT = "scout"
    ANALYST = "analyst"
    STRATEGIST = "strategist"


@dataclass
class AgentMessage:
    """A message from an agent during analysis."""

    agent: AgentRole
    thought_type: ThoughtType | None
    content: str
    is_final: bool = False
    metadata: dict = field(default_factory=dict)


@dataclass
class ProductInfo:
    """Information about a product (yours or competitor's)."""

    name: str
    price: Decimal
    currency: str = "USD"
    features: list[str] = field(default_factory=list)
    reviews_summary: str | None = None
    promo_signals: list[str] = field(default_factory=list)
    source: str = "manual"  # "manual" or "screenshot"


@dataclass
class PricingRecommendation:
    """Final pricing recommendation from the Strategist."""

    recommended_price: Decimal
    confidence: float
    reasoning: str
    price_change_percent: float
    strategy: str  # "increase", "decrease", "maintain"
    risk_level: str  # "low", "medium", "high"
    key_factors: list[str] = field(default_factory=list)
    alternative_prices: list[dict] = field(default_factory=list)


def _unfinished(agent: AgentRole, thought_type: ThoughtType, reason: str) -> list[AgentMessage]:
    """The last two messages of an agent without a result: why, then its end, which has no text
    because the pages mark an agent's last message "Complete"."""
    return [
        AgentMessage(agent=agent, thought_type=thought_type, content=reason),
        AgentMessage(agent=agent, thought_type=thought_type, content="", is_final=True, metadata={"failure": reason}),
    ]


def _shown_price(shown: object) -> Decimal | None:
    """The price above 0 in a screenshot, from the model's reading of it: the text as shown, or a
    number. A price of 0 is none, whatever stands beside it ("$0.00 for 30 days", "$0.00 (was
    $9.99)"), unless it is the shipping's: "$0.00 shipping, $24.99" is 24.99 (2026-12-23)."""
    if isinstance(shown, str):
        price = _price_in_text(shown.strip())
    elif isinstance(shown, (int, float)) and not isinstance(shown, bool) and shown > 0:
        # A float is written out: str() gives 1e-05 or 1e+16, which read as 1 (2026-12-21).
        price = price_in_data(format(Decimal(repr(shown)), "f") if isinstance(shown, float) else str(shown))
    else:
        price = None
    return price or None


def _price_in_text(shown: str) -> Decimal | None:
    """The price in the text of a screenshot; 0 when it shows that, none for a negative number."""
    unsigned, minus = _MINUS.subn(r"\1", shown)
    if minus and price_alone(unsigned) is not None:
        return None
    price = price_in_label(shown)
    if price == 0:
        rest, free_shipping = _FREE_SHIPPING.subn(" ", shown)
        if free_shipping:
            # Read as a sentence: a number without a currency may be the days it takes.
            return next(prices_in_prose(rest), None)
    return price


def _reading_confidence(value: object) -> float | None:
    """The model's confidence in its reading of the screenshot, from 0 to 1, or none. Its raw value
    can be NaN, which is not JSON: the browser drops the message that holds it (2026-12-21)."""
    try:
        return read_confidence(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _currencies_in(text: str) -> frozenset[str] | None:
    """The currencies a price's text may be in: None when it shows no currency, none when it shows
    one this module does not know, or two that cannot both be right ("$ 24.99 EUR")."""
    found: list[frozenset[str]] = []

    def dollar(match: re.Match[str]) -> str:
        letters, space = match.group(1), match.group(2)
        upper = letters.upper() if letters else ""
        named = _NAMED_DOLLARS.get(upper) or (upper if upper in _CODES else None)
        if named and (not space or letters.isupper()):
            found.append(frozenset({named}))
            return " "
        # A word before the sign ("Now $24.99") is left for the codes below; letters on it ("Z$")
        # are a dollar this module does not know.
        found.append(_DOLLARS if not letters or space else frozenset())
        return f" {letters} " if letters and space else " "

    rest = _DOLLAR_SIGN.sub(dollar, text)
    found += [_SIGN_CURRENCIES[sign] for sign in rest if sign in _SIGN_CURRENCIES]
    for word in _WORD.findall(rest):
        if word in _CODES:
            found.append(frozenset({word}))
        elif word.upper() in _CURRENCY_WORDS:
            found.append(_CURRENCY_WORDS[word.upper()])
    return frozenset.intersection(*found) if found else None


def _in_one_currency(yours: str, theirs: object, shown: object) -> bool:
    """Whether two prices can be compared: yours, in currency `yours`, and the competitor's, shown
    as `shown` and said by the model to be in `theirs`. The shown text decides: a currency it names
    must be yours, and the model's must be one the text may mean ("CAD" for a "$" may be right, for
    "€" it is not). A text that shows no currency is in the model's, or taken for yours when the
    model named none."""
    yours = yours.strip().upper()
    named = read_text(theirs).upper()
    said = (_currencies_in(named) or frozenset()) if named else None
    seen = _currencies_in(shown) if isinstance(shown, str) else None
    if seen is None:
        return said is None or yours in said
    return yours in seen and (said is None or not said.isdisjoint(seen))


class VisualPricingAnalyzer:
    """
    Orchestrates multi-agent analysis for visual pricing intelligence.

    Flow:
    1. Scout Agent extracts competitor data from screenshot
    2. Analyst Agent compares with your product
    3. Strategist Agent recommends optimal price

    All agents stream their "thinking" in real-time.
    """

    def __init__(self):
        self.model = DEFAULT_MODEL

    # =========================================================================
    # SCOUT AGENT - Extract competitor data from screenshot
    # =========================================================================

    async def run_scout_agent(self, image_data: bytes, image_type: str = "png") -> AsyncGenerator[AgentMessage]:
        """
        Scout Agent: Extracts product information from competitor screenshot.

        Yields AgentMessage objects with real-time thinking.
        """
        yield AgentMessage(
            agent=AgentRole.SCOUT,
            thought_type=ThoughtType.OBSERVATION,
            content="🔍 Scout Agent activated. Analyzing competitor screenshot...",
        )

        # Use the streaming image analysis
        full_response, broken = "", False
        async for chunk in ai_clients.analyze_image_stream(
            image_data=image_data, image_type=image_type, model=self.model
        ):
            if chunk.is_final:
                broken = bool(chunk.text)  # as in run_analyst_agent
            elif chunk.text:
                full_response += chunk.text
                yield AgentMessage(
                    agent=AgentRole.SCOUT,
                    thought_type=chunk.thought_type or ThoughtType.OBSERVATION,
                    content=chunk.text,
                )

        if broken and full_response:
            yield AgentMessage(
                agent=AgentRole.SCOUT, thought_type=ThoughtType.OBSERVATION, content=DESCRIPTION_NOT_COMPLETE
            )

        # Also get structured data
        structured_result = await ai_clients.analyze_image(
            image_data=image_data, image_type=image_type, model=self.model
        )
        if _shown_price(structured_result.price) is None:
            for message in _unfinished(AgentRole.SCOUT, ThoughtType.DECISION, SCREENSHOT_NOT_READ):
                yield message
            return

        yield AgentMessage(
            agent=AgentRole.SCOUT,
            thought_type=ThoughtType.DECISION,
            content=f"\n\n✅ Scout Agent complete. Extracted: {read_text(structured_result.product_name) or 'a product'} at {structured_result.price}",
            is_final=True,
            metadata={
                # What the model read, as texts, lists of texts and a confidence from 0 to 1: its
                # raw values went out as they came, a NaN confidence too (2026-12-21).
                "extracted_data": {
                    "product_name": read_text(structured_result.product_name) or None,
                    "price": structured_result.price,
                    "currency": read_text(structured_result.currency) or None,
                    "features": read_texts(structured_result.features),
                    "promo_signals": read_texts(structured_result.promo_signals),
                    "confidence": _reading_confidence(structured_result.confidence),
                }
            },
        )

    # =========================================================================
    # ANALYST AGENT - Compare products and market positioning
    # =========================================================================

    async def run_analyst_agent(self, your_product: ProductInfo, competitor_data: dict) -> AsyncGenerator[AgentMessage]:
        """
        Analyst Agent: Compares your product with competitor data.

        Yields AgentMessage objects with real-time analysis.
        """
        yield AgentMessage(
            agent=AgentRole.ANALYST,
            thought_type=ThoughtType.OBSERVATION,
            content="📊 Analyst Agent activated. Comparing products...",
        )

        analysis_prompt = f"""You are a pricing analyst. Compare these two products and provide market positioning analysis.

YOUR PRODUCT:
- Name: {your_product.name}
- Current Price: {your_product.price} {your_product.currency}
- Features: {", ".join(your_product.features) if your_product.features else "Not specified"}

COMPETITOR PRODUCT (from screenshot):
- Name: {competitor_data.get("product_name") or "Unknown"}
- Price: {competitor_data.get("price") or "Unknown"} {competitor_data.get("currency") or ""}
- Features: {", ".join(read_texts(competitor_data.get("features"))) or "Not visible"}
- Promotional Signals: {", ".join(read_texts(competitor_data.get("promo_signals"))) or "None detected"}

Analyze step by step:

1. OBSERVATION: What are the key differences I notice?
2. ANALYSIS: How do these products compare on value proposition?
3. ANALYSIS: What is the price differential and what does it mean?
4. HYPOTHESIS: What market segment is each targeting?
5. DECISION: What is your product's competitive position?

Be specific and use the actual numbers provided."""

        full_response, broken = "", False
        async for chunk in ai_clients.stream_gemini3(analysis_prompt, model=self.model):
            if chunk.is_final:
                broken = bool(chunk.text)  # the last chunk has a text only when the request failed
            elif chunk.text:
                full_response += chunk.text
                yield AgentMessage(
                    agent=AgentRole.ANALYST, thought_type=chunk.thought_type or ThoughtType.ANALYSIS, content=chunk.text
                )

        # Where your price stands beside the competitor's.
        difference, position, detail = None, "unknown", ""
        competitor_price = _shown_price(competitor_data.get("price"))
        if competitor_price and _in_one_currency(
            your_product.currency, competitor_data.get("currency"), competitor_data.get("price")
        ):
            difference = float((your_product.price - competitor_price) / competitor_price * 100)
            position = "premium" if difference > 5 else "discount" if difference < -5 else "competitive"
            detail = f" ({difference:+.1f}% vs competitor)"
        elif competitor_price:
            detail = " (the two prices are in different currencies)"
        result = f"Position: {position}{detail}"
        analysis = {
            "price_differential_percent": difference,
            "market_position": position,
            "full_analysis": full_response,
        }
        if full_response.strip() and not broken:
            yield AgentMessage(
                agent=AgentRole.ANALYST,
                thought_type=ThoughtType.DECISION,
                content=f"\n\n✅ Analyst Agent complete. {result}",
                is_final=True,
                metadata={"analysis": analysis},
            )
            return

        # The position holds without the model's text: it comes from the two prices.
        reason = f"{COMPARISON_NOT_DONE} {result}"
        for message in _unfinished(AgentRole.ANALYST, ThoughtType.DECISION, reason):
            if message.is_final:
                message.metadata["analysis"] = analysis
            yield message

    # =========================================================================
    # STRATEGIST AGENT - Recommend optimal pricing
    # =========================================================================

    async def run_strategist_agent(
        self, your_product: ProductInfo, competitor_data: dict, analysis_data: dict
    ) -> AsyncGenerator[AgentMessage]:
        """
        Strategist Agent: Recommends optimal pricing strategy.

        Yields AgentMessage objects with real-time strategic thinking.
        """
        yield AgentMessage(
            agent=AgentRole.STRATEGIST,
            thought_type=ThoughtType.OBSERVATION,
            content="🎯 Strategist Agent activated. Formulating pricing strategy...",
        )

        difference = analysis_data.get("price_differential_percent")
        strategy_prompt = f"""You are a pricing strategist. Based on the competitive analysis, recommend an optimal price.

YOUR PRODUCT:
- Name: {your_product.name}
- Current Price: {your_product.price} {your_product.currency}
- Features: {", ".join(your_product.features) if your_product.features else "Standard features"}

COMPETITOR:
- Name: {competitor_data.get("product_name") or "Competitor"}
- Price: {competitor_data.get("price") or "Unknown"} {competitor_data.get("currency") or ""}
- Promos: {", ".join(read_texts(competitor_data.get("promo_signals"))) or "None"}

ANALYSIS:
- Your position: {analysis_data.get("market_position") or "unknown"}
- Price differential: {"unknown" if difference is None else f"{difference:+.1f}%"}

Provide your strategic recommendation:

1. OBSERVATION: What key factors should drive this pricing decision?
2. ANALYSIS: What are the risks and opportunities at different price points?
3. HYPOTHESIS: If we change price, what market response do we expect?
4. RECOMMENDATION: What specific price do you recommend and why?

End with a JSON block containing your final recommendation, with the recommended price in {your_product.currency}, the currency of your price:
```json
{{
  "recommended_price": <a JSON number, in {your_product.currency}>,
  "confidence": <0.0-1.0>,
  "strategy": "increase|decrease|maintain",
  "risk_level": "low|medium|high",
  "key_factors": ["factor1", "factor2", "factor3"]
}}
```"""

        full_response, broken = "", False
        async for chunk in ai_clients.stream_gemini3(strategy_prompt, model=self.model):
            if chunk.is_final:
                broken = bool(chunk.text)  # as in run_analyst_agent
            elif chunk.text:
                full_response += chunk.text
                yield AgentMessage(
                    agent=AgentRole.STRATEGIST,
                    thought_type=chunk.thought_type or ThoughtType.RECOMMENDATION,
                    content=chunk.text,
                )

        recommendation = None
        problem = RECOMMENDATION_UNREADABLE if full_response.strip() and not broken else RECOMMENDATION_FAILED
        try:
            recommendation = self._read_recommendation(full_response, your_product)
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            logger.warning("Strategist answer could not be used: %s", type(exc).__name__)
        if recommendation is None:
            for message in _unfinished(AgentRole.STRATEGIST, ThoughtType.DECISION, problem):
                yield message
            return

        # FIX: Convert Decimal to float for JSON serialization
        yield AgentMessage(
            agent=AgentRole.STRATEGIST,
            thought_type=ThoughtType.RECOMMENDATION,
            content=f"\n\n✅ Strategist Agent complete. Recommended: {recommendation.recommended_price} {your_product.currency} ({recommendation.price_change_percent:+.1f}%)",
            is_final=True,
            metadata={
                "recommendation": {
                    "recommended_price": float(recommendation.recommended_price),
                    "currency": your_product.currency,
                    "confidence": recommendation.confidence,
                    "strategy": recommendation.strategy,
                    "risk_level": recommendation.risk_level,
                    "price_change_percent": recommendation.price_change_percent,
                    "key_factors": recommendation.key_factors,
                    "reasoning": recommendation.reasoning,
                }
            },
        )

    @staticmethod
    def _read_recommendation(response: str, your_product: ProductInfo) -> PricingRecommendation:
        """
        The Strategist's answer as a recommendation: the JSON at its end, and the text before it as
        the reasoning. KeyError, TypeError, ValueError or OverflowError when it holds no JSON with a
        price above 0 and a confidence. The change and the strategy follow from the two prices.
        """
        pattern = _JSON_BLOCK if _JSON_BLOCK.search(response) else _BARE_JSON
        blocks = pattern.findall(response)
        if not blocks:
            raise ValueError("no JSON in the answer")
        data = json.loads(blocks[-1])

        price = read_price(data["recommended_price"])
        current = your_product.price
        risk = read_text(data.get("risk_level")).lower()
        return PricingRecommendation(
            recommended_price=price,
            confidence=read_confidence(data["confidence"]),
            reasoning=pattern.sub("", response).strip(),
            price_change_percent=float((price - current) / current * 100) if current else 0.0,
            strategy="increase" if price > current else "decrease" if price < current else "maintain",
            risk_level=risk if risk in RISK_LEVELS else "unknown",
            key_factors=read_texts(data.get("key_factors")),
        )

    # =========================================================================
    # FULL ORCHESTRATION - Run all agents in sequence
    # =========================================================================

    async def analyze(
        self,
        image_data: bytes,
        image_type: str,
        your_product_name: str,
        your_product_price: float,
        your_product_currency: str = "USD",
        your_product_features: list[str] | None = None,
    ) -> AsyncGenerator[AgentMessage]:
        """
        Run the full multi-agent analysis pipeline.

        Args:
            image_data: Competitor screenshot bytes
            image_type: Image MIME type (png, jpeg, etc.)
            your_product_name: Your product name
            your_product_price: Your current price
            your_product_currency: Currency code
            your_product_features: List of your product features

        Yields:
            AgentMessage objects from each agent in sequence. An agent without a result ends with a
            message whose metadata has "failure", the reason that the merchant read before it.
        """
        your_product = ProductInfo(
            name=your_product_name,
            price=Decimal(str(your_product_price)),
            currency=your_product_currency,
            features=your_product_features or [],
            source="manual",
        )

        # Phase 1: Scout Agent
        competitor_data = {}
        async for msg in self.run_scout_agent(image_data, image_type):
            yield msg
            if msg.is_final and msg.metadata.get("extracted_data"):
                competitor_data = msg.metadata["extracted_data"]

        if not competitor_data:  # the Scout has said why
            return

        # Phase 2: Analyst Agent
        analysis_data = {}
        async for msg in self.run_analyst_agent(your_product, competitor_data):
            yield msg
            if msg.is_final and msg.metadata.get("analysis"):
                analysis_data = msg.metadata["analysis"]

        # Phase 3: Strategist Agent
        async for msg in self.run_strategist_agent(your_product, competitor_data, analysis_data):
            yield msg


# Singleton instance
visual_analyzer = VisualPricingAnalyzer()
