"""
services/ai_answer.py: the numbers and texts of a model's JSON answer, as a merchant is shown them.
A value that is not what was asked for raises; nothing is made up (BUG-607, BUG-623).
"""

import json
import time
from decimal import Decimal

import pytest

from services.ai_answer import read_confidence, read_json_object, read_price, read_text, read_texts

UNREADABLE = (TypeError, ValueError, OverflowError)


class TestPrice:
    @pytest.mark.parametrize(
        ("value", "price"),
        [
            (27.99, "27.99"),
            (28, "28"),
            ("27.99", "27.99"),
            (" 27.99 ", "27.99"),
            ("$27.99", "27.99"),
            ("US$27.99", "27.99"),
            ("27.99 USD", "27.99"),
            ("€27,99", "27.99"),
            ("27,99 €", "27.99"),
            ("1,299.00", "1299.00"),
            ("1.299,00 EUR", "1299.00"),
            ("12.500", "12.500"),  # in JSON a "." is the decimal point
            (0.01, "0.01"),
            ("$0.01", "0.01"),
            (99_999_999.99, "99999999.99"),
        ],
    )
    def test_it_is_read(self, value, price):
        assert read_price(value) == Decimal(price)

    @pytest.mark.parametrize(
        "value",
        [None, True, [], {}, "", "about 100", "between 20 and 30", "20-30", "-5", "1.2.3", 0, -5, "0", "0.00", 10**400],
        ids=lambda value: repr(value)[:20],
    )
    def test_anything_else_raises(self, value):
        with pytest.raises(UNREADABLE):
            read_price(value)

    @pytest.mark.parametrize("value", [0.001, "0.001", 1e-300, 100_000_000, "$100,000,000", 1e307])
    def test_a_price_no_product_can_have_raises(self, value):
        """Shown as $0.00, or a change in percent that overflows (2026-12-23)."""
        with pytest.raises(UNREADABLE):
            read_price(value)

    @pytest.mark.parametrize("answer", ["NaN", "Infinity", "-Infinity"])
    def test_json_numbers_no_browser_reads_raise(self, answer):
        with pytest.raises(UNREADABLE):
            read_price(json.loads(answer))


class TestConfidence:
    @pytest.mark.parametrize(
        ("value", "confidence"),
        [(0, 0.0), (0.85, 0.85), (1, 1.0), ("0.85", 0.85), (85, 0.85), (100, 1.0), ("85%", 0.85), ("5 %", 0.05)],
    )
    def test_it_is_read(self, value, confidence):
        assert read_confidence(value) == pytest.approx(confidence)

    @pytest.mark.parametrize(
        "value",
        [None, True, "high", "", -0.1, 1.2, 8, 10, 101, "120%", "-5%", float("nan"), float("inf"), 10**400],
        ids=lambda value: repr(value)[:20],
    )
    def test_anything_else_raises(self, value):
        with pytest.raises(UNREADABLE):
            read_confidence(value)


class TestTexts:
    def test_a_text(self):
        assert read_text("  low ") == "low"
        assert [read_text(value) for value in (None, 5, ["low"], {})] == [""] * 4

    def test_a_text_that_can_be_sent(self):
        """Half a surrogate pair in an answer's text made /visual-pricing/analyze-sync answer 500."""
        text = read_text(json.loads('"Mug \\ud83d for tea \\ud83c\\udf75"'))

        assert text == "Mug  for tea 🍵"
        text.encode("utf-8")

    def test_a_list_of_texts(self):
        assert read_texts(["a", " b ", "", None, 5]) == ["a", "b"]
        assert [read_texts(value) for value in (None, "a", {"a": 1})] == [[]] * 3


class TestReadJsonObject:
    """The last JSON object of an answer, also with prose or a fence around it (2026-12-21)."""

    @pytest.mark.parametrize(
        ("answer", "expected"),
        [
            ('{"a": 1}', {"a": 1}),
            ('Here is the JSON: {"a": 1}', {"a": 1}),
            ('```json\n{"a": {"b": 2}}\n```', {"a": {"b": 2}}),
            ('{"a": 1} and then {"a": 2}', {"a": 2}),
            ('{"a": {"b": 2}} is the answer', {"a": {"b": 2}}),
            ('{broken {"a": 3}', {"a": 3}),
            ('{"text": "a } and a { in a text"}', {"text": "a } and a { in a text"}),
            ('[{"a": 4}]', {"a": 4}),
        ],
    )
    def test_the_last_object_is_read(self, answer, expected):
        assert read_json_object(answer) == expected

    @pytest.mark.parametrize("answer", [None, "", "no JSON at all", "[1, 2]", '"text"', "{not json}", "{"])
    def test_an_answer_without_an_object_raises(self, answer):
        with pytest.raises(ValueError):
            read_json_object(answer)

    @pytest.mark.parametrize("answer", ["{" * 40_000, '{"a":' * 8_000, '{"a":[' * 8_000], ids=lambda text: text[:6])
    def test_an_answer_of_openings_only_raises_at_once(self, answer):
        """Each "{" was read to the end: up to 10 s of the event loop. Too deep a nesting raised RecursionError."""
        started = time.process_time()

        with pytest.raises(ValueError):
            read_json_object(answer)

        assert time.process_time() - started < 1
