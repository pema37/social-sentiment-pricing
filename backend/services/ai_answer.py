"""
Reads the fields of a model's JSON answer that a merchant is shown: a price, a confidence, texts.

A value that is not what was asked for raises (TypeError, ValueError or OverflowError), and the
caller then has no answer: what a model leaves out is never made up (BUG-607, BUG-623). json.loads
also reads NaN and Infinity, which the browser's JSON.parse refuses.
"""

import json
import math
from decimal import Decimal

from services.price_text import price_alone

# The prices an answer may hold, and the merchant's own on the routes that ask for one: in cents, up
# to what a product's price column holds. Outside them a change in percent can overflow to inf or
# become NaN, which the browser's JSON.parse refuses, so the recommendation never shows; a price
# under a cent shows as "$0.00".
MIN_PRICE = 0.01
MAX_PRICE = 99_999_999.99

# An answer with more "{" than this that start no JSON object holds none. Each is read to where it
# breaks, so an answer of nothing else (cut off, or one the model repeats itself in) kept the event
# loop busy for seconds.
MAX_BROKEN_OBJECTS = 50


def read_json_object(answer: str | None) -> dict:
    """
    The last JSON object of a model's answer, also with prose or a markdown fence around it (a
    model asked for JSON alone can still write "Here is the JSON:" first). ValueError when the
    answer holds none, also for no answer at all (the model stopped while thinking).
    """
    text = answer or ""
    decoder = json.JSONDecoder()
    found = None
    broken = 0
    start = text.find("{")
    while start != -1:
        try:
            found, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):  # RecursionError: nested deeper than Python reads
            broken += 1
            if broken > MAX_BROKEN_OBJECTS:
                raise ValueError("no readable JSON in the answer") from None
            end = start + 1
        start = text.find("{", end)
    if not isinstance(found, dict):
        raise ValueError("no JSON object in the answer")
    return found


def _finite(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise TypeError("not a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("not a finite number")
    return number


def read_price(value: object) -> Decimal:
    """
    A price from MIN_PRICE to MAX_PRICE: a number, or a text with nothing but the price and its
    currency.
    """
    if isinstance(value, str):
        price = price_alone(value)
        if price is None:
            raise ValueError("not a price")
    else:
        _finite(value)
        price = Decimal(str(value))
    if not MIN_PRICE <= float(price) <= MAX_PRICE:
        raise ValueError("a price outside the bounds")
    return price


def read_confidence(value: object) -> float:
    """
    A confidence from 0 to 1. Every prompt asks for that; 85 or "85%" can only be a percentage. A
    number between 1 and 10 can also be a slip or a mark out of ten, so it is none.
    """
    number = _finite(value.strip().removesuffix("%") if isinstance(value, str) else value)
    if (isinstance(value, str) and value.strip().endswith("%") and 0 <= number <= 100) or 10 < number <= 100:
        return number / 100
    if not 0 <= number <= 1:
        raise ValueError("a confidence outside 0 to 1")
    return number


def read_text(value: object) -> str:
    """
    `value` when it is a text, else no text. Without half a surrogate pair ("\\ud83d" alone), which
    JSON can escape but no answer of ours can be sent with.
    """
    return value.encode("utf-8", "ignore").decode("utf-8").strip() if isinstance(value, str) else ""


def read_texts(value: object) -> list[str]:
    """The texts in `value` when it is a list, else none."""
    return [text for text in map(read_text, value) if text] if isinstance(value, list) else []
