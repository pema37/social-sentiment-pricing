"""
BUG-623: the Visual Pricing analysis recommended prices that nothing supported.

  * An answer of the Strategist that could not be read became a recommendation: the merchant's own
    price, "maintain", 30% confidence.
  * A screenshot that could not be read was announced as "Extracted: None at None"; two more
    requests then compared the product with nothing.
  * An unknown price difference was passed on as "+0.0%", and "29,99 €" was read as 2999.

Until 2026-12-21 this file tested a copy of the parser that it held itself. These tests run
services/ai_trend_analysis/visual_analyzer.py, with a stand-in for its AI client only.
"""

import importlib
import json
import time
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

from services.ai_trend_analysis.ai_clients import ImageAnalysisResult, StreamChunk, ThoughtType
from services.ai_trend_analysis.visual_analyzer import (
    COMPARISON_NOT_DONE,
    RECOMMENDATION_FAILED,
    RECOMMENDATION_UNREADABLE,
    SCREENSHOT_NOT_READ,
    ProductInfo,
    VisualPricingAnalyzer,
)

# The module: the package has its singleton under the same name.
visual = importlib.import_module("services.ai_trend_analysis.visual_analyzer")

UNREADABLE = (KeyError, TypeError, ValueError, OverflowError)


def product(price: str = "29.99", currency: str = "USD") -> ProductInfo:
    return ProductInfo(name="Wireless Earbuds", price=Decimal(price), currency=currency)


def fenced(**fields) -> str:
    return f"```json\n{json.dumps(fields)}\n```"


def read(answer: str, **yours):
    return VisualPricingAnalyzer._read_recommendation(answer, product(**yours))


# ── The Strategist's answer ──────────────────────────────────────────────────


class TestTheStrategistsAnswer:
    @pytest.mark.parametrize(
        "answer",
        [
            fenced(recommended_price=24.99, confidence=0.85),
            '```\n{"recommended_price": 24.99, "confidence": 0.85}\n```',
            'I recommend {"recommended_price": 24.99, "confidence": 0.85} for this product.',
            "Análisis 🏷️ " * 1000 + fenced(recommended_price=24.99, confidence=0.85) + "\nDone." * 1000,
            fenced(recommended_price="$24.99", confidence="85%"),
        ],
        ids=["fenced", "no-language", "bare", "in-a-long-text", "as-texts"],
    )
    def test_its_json_is_read(self, answer):
        result = read(answer)

        assert (result.recommended_price, result.confidence) == (Decimal("24.99"), 0.85)

    def test_the_last_json_is_the_answer(self):
        """The prompt asks for it at the end; until BUG-623 the first one was read."""
        answer = f"{fenced(recommended_price=19.99, confidence=0.5)}\nOn second thought:\n" + fenced(
            recommended_price=26.99, confidence=0.8
        )

        assert read(answer).recommended_price == Decimal("26.99")

    @pytest.mark.parametrize(
        ("current", "recommended", "change", "strategy"),
        [
            ("100", 90, -10.0, "decrease"),
            ("100", 150, 50.0, "increase"),
            ("100", 100, 0.0, "maintain"),
            ("100", 100.01, 0.01, "increase"),
            ("29.99", 299.99, 900.3, "increase"),
            ("0", 9.99, 0.0, "increase"),
        ],
    )
    def test_the_change_and_the_strategy_follow_from_the_two_prices(self, current, recommended, change, strategy):
        answer = fenced(recommended_price=recommended, confidence=0.8, strategy="hold", price_change_percent=77)

        result = read(answer, price=current)

        assert result.price_change_percent == pytest.approx(change, abs=0.01)
        assert result.strategy == strategy

    def test_the_reasoning_is_the_text_without_the_json(self):
        json_block = fenced(recommended_price=24.99, confidence=0.8)

        result = read(f"The competitor is cheaper.\n\n{json_block}\n\nWatch the reviews.")

        assert result.reasoning.startswith("The competitor is cheaper.")
        assert result.reasoning.endswith("Watch the reviews.")
        assert "recommended_price" not in result.reasoning
        assert "```" not in result.reasoning

    def test_what_it_leaves_out_is_not_made_up(self):
        result = read(fenced(recommended_price=24.99, confidence=0.8, risk_level="severe", key_factors="demand"))

        assert (result.risk_level, result.key_factors) == ("unknown", [])

    @pytest.mark.parametrize("risk", ["low", "Medium", " HIGH "])
    def test_the_risk_levels(self, risk):
        assert read(fenced(recommended_price=24.99, confidence=0.8, risk_level=risk)).risk_level == risk.strip().lower()

    @pytest.mark.parametrize(
        "answer",
        [
            "",
            "You should lower the price.",
            "```json\n{broken json}\n```",
            "```json\n[24.99]\n```",
            fenced(confidence=0.8),
            fenced(recommended_price=24.99),
            fenced(recommended_price=None, confidence=0.8),
            fenced(recommended_price=0, confidence=0.8),
            fenced(recommended_price=-5, confidence=0.8),
            fenced(recommended_price="about 25", confidence=0.8),
            fenced(recommended_price=float("nan"), confidence=0.8),
            fenced(recommended_price=float("inf"), confidence=0.8),
            fenced(recommended_price=0.001, confidence=0.8),
            fenced(recommended_price=1e307, confidence=0.8),
            fenced(recommended_price=24.99, confidence="high"),
            fenced(recommended_price=24.99, confidence=-1),
        ],
        ids=lambda answer: repr(answer)[:60],
    )
    def test_an_unusable_answer_is_none(self, answer):
        with pytest.raises(UNREADABLE):
            read(answer)


# ── The whole run ────────────────────────────────────────────────────────────


class Broken(str):
    """An answer whose stream breaks off: ai_clients then ends with a text of its own."""


DESCRIPTION_NOT_COMPLETE = "\n\n⚠ The description above is not complete."


class FakeClients:
    """ai_clients: what the screenshot shows, then the answers of the Analyst and the Strategist."""

    description = "A product page."

    def __init__(self, reading: ImageAnalysisResult, *answers: str):
        self.reading = reading
        self.answers = list(answers)
        self.prompts: list[str] = []

    async def analyze_image_stream(self, **_kwargs):
        yield StreamChunk(text=str(self.description), thought_type=ThoughtType.OBSERVATION)
        yield StreamChunk(text="It failed." if isinstance(self.description, Broken) else "", is_final=True)

    async def analyze_image(self, **_kwargs):
        return self.reading

    async def stream_gemini3(self, prompt, **_kwargs):
        self.prompts.append(prompt)
        answer = self.answers.pop(0)
        if answer:
            yield StreamChunk(text=str(answer), thought_type=ThoughtType.ANALYSIS)
        yield StreamChunk(text="The AI request failed." if isinstance(answer, Broken) else "", is_final=True)


def shows(price="$24.99", name="Rival Buds", currency="USD") -> ImageAnalysisResult:
    return ImageAnalysisResult(product_name=name, price=price, currency=currency, confidence=0.9)


ANALYSIS = "The rival is cheaper."
ANSWER = "Go a little lower.\n" + fenced(recommended_price=26.99, confidence=0.8, risk_level="low")


@pytest.fixture
def run(monkeypatch):
    """Runs an analysis of a product at 29.99 with these answers; returns (messages, client)."""

    async def analyze(reading, *answers, price=29.99, currency="USD"):
        clients = FakeClients(reading, *answers)
        monkeypatch.setattr(visual, "ai_clients", clients)
        stream = VisualPricingAnalyzer().analyze(b"png", "png", "Wireless Earbuds", price, currency)
        return [message async for message in stream], clients

    return analyze


def last(messages, agent):
    return [message for message in messages if message.agent == agent][-1]


def said(messages) -> str:
    return "\n".join(message.content for message in messages)


class TestAnAnalysis:
    async def test_recommends_a_price(self, run):
        messages, _clients = await run(shows(), ANALYSIS, ANSWER, currency="CAD")

        recommendation = messages[-1].metadata["recommendation"]
        assert messages[-1].is_final
        assert recommendation["recommended_price"] == 26.99
        assert recommendation["currency"] == "CAD"
        assert (recommendation["strategy"], recommendation["risk_level"]) == ("decrease", "low")
        assert recommendation["reasoning"] == "Go a little lower."
        assert said(messages).count("✅") == 3
        assert DESCRIPTION_NOT_COMPLETE not in said(messages)

    async def test_a_description_that_broke_off_says_so(self, run, monkeypatch):
        """BUG-710. The run goes on: the price is read by a request of its own."""
        monkeypatch.setattr(FakeClients, "description", Broken("A product pa"))

        messages, _clients = await run(shows(), ANALYSIS, ANSWER)

        assert [message.content for message in messages[1:3]] == ["A product pa", DESCRIPTION_NOT_COMPLETE]
        assert messages[-1].metadata["recommendation"]["recommended_price"] == 26.99

    @pytest.mark.parametrize(
        "reading",
        [
            ImageAnalysisResult(raw_text="", confidence=0.0),  # the request failed
            ImageAnalysisResult(raw_text="Gemini 3 client not available"),
            shows(price=None),
            shows(price="Contact us"),
            shows(price="$0.00"),
            shows(price=0),
            shows(price=["$24.99"]),
            shows(price="$0.00 for 30 days"),
            shows(price=-1),
        ],
        ids=[
            "request-failed",
            "no-client",
            "no-price",
            "no-number",
            "zero",
            "zero-number",
            "a-list",
            "free-trial",
            "negative",
        ],
    )
    async def test_stops_when_the_screenshot_shows_no_price(self, run, reading):
        messages, clients = await run(reading)

        assert [(message.content, message.is_final) for message in messages[-2:]] == [
            (SCREENSHOT_NOT_READ, False),
            ("", True),
        ]
        assert messages[-1].metadata == {"failure": SCREENSHOT_NOT_READ}
        assert clients.prompts == []  # nothing to compare: no paid request
        assert "✅" not in said(messages)
        assert "None" not in said(messages)

    @pytest.mark.parametrize(
        ("answer", "reason"),
        [
            ("I would lower it.", RECOMMENDATION_UNREADABLE),
            (fenced(recommended_price=-5, confidence=0.9), RECOMMENDATION_UNREADABLE),
            ("", RECOMMENDATION_FAILED),
            (Broken(""), RECOMMENDATION_FAILED),
            (Broken('Lower it.\n```json\n{"recommended_pr'), RECOMMENDATION_FAILED),
        ],
        ids=["no-json", "negative", "no-text", "request-failed", "broke-off"],
    )
    async def test_recommends_nothing_without_a_usable_answer(self, run, answer, reason):
        messages, _clients = await run(shows(), ANALYSIS, answer)

        assert [(message.content, message.is_final) for message in messages[-2:]] == [(reason, False), ("", True)]
        assert messages[-1].metadata == {"failure": reason}
        assert "Strategist Agent complete" not in said(messages)

    async def test_an_answer_that_was_whole_when_the_stream_broke_is_used(self, run):
        messages, _clients = await run(shows(), ANALYSIS, Broken(ANSWER))

        assert messages[-1].metadata["recommendation"]["recommended_price"] == 26.99

    async def test_the_log_has_nothing_of_the_answer(self, run, monkeypatch):
        logger = MagicMock()
        monkeypatch.setattr(visual, "logger", logger)

        await run(shows(), ANALYSIS, "SECRET ```json\n{SECRET}\n```")

        logger.warning.assert_called_once_with("Strategist answer could not be used: %s", "JSONDecodeError")
        assert "SECRET" not in str(logger.mock_calls)


class TestTheComparison:
    @pytest.mark.parametrize("analysis", ["", Broken(""), Broken("The rival")], ids=["no-text", "failed", "broke-off"])
    async def test_a_comparison_that_failed_is_not_announced_as_complete(self, run, analysis):
        messages, clients = await run(shows(), analysis, ANSWER)

        analyst = last(messages, "analyst")
        reason = f"{COMPARISON_NOT_DONE} Position: premium (+20.0% vs competitor)"
        assert (analyst.content, analyst.is_final, analyst.metadata["failure"]) == ("", True, reason)
        assert reason in said(messages)
        assert "Analyst Agent complete" not in said(messages)
        # The position comes from the two prices: the Strategist has what it needs.
        assert "- Price differential: +20.0%" in clients.prompts[1]
        assert messages[-1].metadata["recommendation"]["recommended_price"] == 26.99

    @pytest.mark.parametrize(
        ("shown", "position", "difference"),
        [
            ("$24.99", "premium", 20.0),
            (24.99, "premium", 20.0),
            ("29,99 $", "competitive", 0.0),  # was read as 2999
            ("$1,299.00", "discount", -97.7),
            ("1 299,00 $", "discount", -97.7),
        ],
    )
    async def test_the_competitors_price_is_read_as_shown(self, run, shown, position, difference):
        messages, _clients = await run(shows(price=shown), ANALYSIS, ANSWER)

        analysis = last(messages, "analyst").metadata["analysis"]
        assert analysis["market_position"] == position
        assert analysis["price_differential_percent"] == pytest.approx(difference, abs=0.05)

    @pytest.mark.parametrize(
        ("yours", "theirs", "shown", "compared"),
        [
            ("EUR", "EUR", "24,99 €", True),
            ("eur ", "€", "24,99 €", True),
            ("USD", None, "24.99", True),  # not named: taken for yours
            ("CAD", "USD", "$24.99", True),  # a "$" may be a Canadian one
            ("CAD", "$", "$24.99", True),
            ("CAD", "USD", "US$24.99", False),
            ("CAD", None, "U.S.$24.99", False),
            ("CAD", "USD", "24.99 USD", False),
            ("USD", "EUR", "24,99 €", False),
            ("GBP", "USD", "$24.99", False),
            # The shown text names the currency: the model's code does not make it yours.
            ("USD", "CAD", "$24.99 CAD", False),
            ("USD", "CAD", "CAD $24.99", False),
            ("USD", "AUD", "AU $24.99", False),
            ("USD", "AUD", "A$24.99", False),
            ("USD", "USD", "C$24.99", False),
            ("USD", "USD", "24,99 €", False),
            ("USD", None, "€29,99", False),  # not named, but the text shows a euro
            ("USD", None, "$24.99 CAD", False),
            ("USD", None, "199 kr", False),
            ("EUR", None, "$24.99", False),  # a "$" is no euro
            ("CAD", "EUR", "$24.99", False),  # the model and the text disagree
            ("USD", "USD", "$ 24.99 EUR", False),  # the text disagrees with itself
            ("USD", "Z$", "Z$24.99", False),  # a dollar that is none of the known ones
            ("USD", "US DOLLAR", "24.99", False),  # named, but not as a currency we know
            # ... and agrees with yours.
            ("CAD", "CAD", "$24.99 CAD", True),
            ("CAD", None, "CAD $24.99", True),
            ("CAD", None, "C$24.99", True),
            ("CAD", None, "CAD$24.99", True),
            ("USD", None, "US$24.99", True),
            ("USD", "USD", "Now $24.99", True),
            ("USD", None, "$24.99", True),
            ("AUD", "$", "AU $24.99", True),
            ("USD", None, "U.S.$24.99", True),
            ("USD", None, "Now only U.S.$24.99", True),
            ("USD", None, "Now.Only.$24.99", False),  # nothing we know
            ("BRL", None, "R$ 24,99", True),
            ("EUR", None, "29,99 EUR", True),
            ("JPY", "JPY", "¥2,499", True),
            ("CNY", "CNY", "¥249", True),
        ],
    )
    async def test_prices_in_two_currencies_are_not_compared(self, run, yours, theirs, shown, compared):
        messages, clients = await run(shows(price=shown, currency=theirs), ANALYSIS, ANSWER, currency=yours)

        analyst = last(messages, "analyst")
        assert (analyst.metadata["analysis"]["price_differential_percent"] is not None) is compared
        assert ("the two prices are in different currencies" in analyst.content) is not compared
        # An unknown difference is not "+0.0%".
        assert ("- Price differential: unknown" in clients.prompts[1]) is not compared


@pytest.mark.parametrize("unit", ["x", "x.", "x ", "Now ", "$", "x$", ".", "0", "€ "])
def test_a_long_text_beside_the_price_is_read_at_once(unit):
    """With the word "Geschwindigkeitsbegrenzung" beside a price, the server stood still for 26 s (BUG-671)."""
    started = time.process_time()
    visual._currencies_in(unit * 22 + " 24.99")  # each letter more doubled the time: 1.6 s for these 22

    assert time.process_time() - started < 0.5
    for shown in (unit * 5000 + " 24.99", "24.99 " + unit * 5000):
        visual._in_one_currency("USD", "USD", shown)
        visual._shown_price(shown)

    assert time.process_time() - started < 5


class TestWhatTheScoutRead:
    """2026-12-21: the price beside a free shipping, a number written out, and the model's other
    values as texts and a confidence from 0 to 1."""

    @pytest.mark.parametrize(
        ("shown", "price"),
        [
            ("$0.00 shipping, $24.99", "24.99"),  # was 0: "the screenshot could not be read"
            ("$0.00 shipping, 24.99", "24.99"),
            ("Shipping: $0.00, $1,299.00", "1299.00"),
            ("24.99 + $0 delivery", "24.99"),
            ("0,00 € shipping, 24,99 €", "24.99"),
            ("$0.00 shipping (was $4.99), $24.99", "24.99"),
            ("$0.00 shipping on orders over $35, $24.99", "24.99"),
            ("$24.99", "24.99"),
            ("-20% $24.99", "24.99"),  # a discount, not a negative price
            (24.99, "24.99"),
            (1e-05, "0.00001"),  # str() gave "1e-05", read as 1
            (1e16, "10000000000000000"),  # "1e+16", read as 1
            (25, "25"),
        ],
    )
    def test_the_price_shown(self, shown, price):
        assert visual._shown_price(shown) == Decimal(price)

    @pytest.mark.parametrize(
        "shown", [float("nan"), float("inf"), 10**400, True, "$0.00", 0.0, None, ["$24.99"]], ids=repr
    )
    def test_no_price(self, shown):
        assert visual._shown_price(shown) is None

    @pytest.mark.parametrize(
        "shown",
        [
            "$0.00 for 30 days",
            "$0 down, 24 months",
            "$0 down, $24.99/month",
            "0,00 € / 12 Monate",
            "$0.00 (was $9.99)",
            "$0.00 $9.99",  # the old price, struck through
            "Free 2-day shipping $0.00",
            "$0.00 shipping in 3 days",
            "$0.00 shipping (was $4.99)",
            "$0.00 shipping on orders over $35",
            "$0.00, shipping $4.99",
            "$0.00 + $0.00 shipping, was $9.99",
        ],
    )
    def test_a_free_offer_has_no_other_price(self, shown):
        """2026-12-23: the next number above 0 was taken: 30 days, 24 months, the old price."""
        assert visual._shown_price(shown) is None

    @pytest.mark.parametrize(
        "shown", [-1, -24.99, "-1", "-24.99", "-$5.00", "$-5.00", "\u22125,00 €", "USD -5.00"], ids=repr
    )
    def test_a_negative_number_is_no_price(self, shown):
        """2026-12-23: the sign was lost, and a -1 for "not visible" was a price of 1."""
        assert visual._shown_price(shown) is None

    async def test_a_label_with_a_free_shipping_price_is_compared(self, run):
        messages, _clients = await run(shows(price="$0.00 shipping, $24.99"), ANALYSIS, ANSWER)

        analysis = last(messages, "analyst").metadata["analysis"]
        assert (analysis["market_position"], analysis["price_differential_percent"]) == (
            "premium",
            pytest.approx(20.0, abs=0.05),
        )

    async def test_what_the_scout_passes_on_can_be_sent_as_json(self, run):
        reading = ImageAnalysisResult(
            product_name=42,
            price="$24.99",
            currency={"code": "USD"},
            features="wireless",
            promo_signals=["50% off", 7, None, "  "],
            confidence=float("nan"),
        )

        messages, _clients = await run(reading, ANALYSIS, ANSWER)

        extracted = last(messages, "scout").metadata["extracted_data"]
        assert extracted == {
            "product_name": None,
            "price": "$24.99",
            "currency": None,
            "features": [],
            "promo_signals": ["50% off"],
            "confidence": None,
        }
        json.dumps(extracted, allow_nan=False)  # a NaN is not JSON: the browser drops the message
        assert "Extracted: a product at $24.99" in said(messages)

    @pytest.mark.parametrize(("confidence", "expected"), [(0.9, 0.9), ("85%", 0.85), (85, 0.85), ("high", None)])
    async def test_the_confidence_is_from_0_to_1(self, run, confidence, expected):
        reading = shows()
        reading.confidence = confidence

        messages, _clients = await run(reading, ANALYSIS, ANSWER)

        assert last(messages, "scout").metadata["extracted_data"]["confidence"] == expected

    async def test_the_strategist_is_told_the_currency_of_the_price(self, run):
        _messages, clients = await run(shows(price="CA$24.99", currency="CAD"), ANALYSIS, ANSWER, currency="CAD")

        assert '"recommended_price": <a JSON number, in CAD>' in clients.prompts[1]
        assert "with the recommended price in CAD, the currency of your price" in clients.prompts[1]
