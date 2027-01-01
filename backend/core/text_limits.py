# backend/core/text_limits.py
"""
Limits for the texts of a request, counted as an answer holds them: in bytes of JSON in UTF-8.

A page of a hundred products or pricing rules has all of their texts. A plain letter takes one byte of it, an accented
one two, an emoji four, and a control character, written as \\u0001, six: with limits that counted characters such a
page could be an answer of 174 MB (BUG-675).

The refusals are for a merchant. They name what is too long, because a page shows them without the field's name.
"""

import json
from typing import Annotated

from pydantic import BeforeValidator, StringConstraints
from pydantic_core import PydanticCustomError

# For the merchant, who counts characters. A quotation mark and a line break take two bytes.
SOME_COUNT_MORE = "Accented letters, other alphabets, emoji, quotation marks and line breaks count as more than one."


def takes_more_than(limit: int, texts: list[str]) -> bool:
    """
    Whether `texts` take more than `limit` bytes together, without the quotation marks around them. Each character
    takes one at least: texts far over the limit are known by their length, and never encoded.
    """
    if sum(map(len, texts)) > limit:
        return True
    return sum(len(json.dumps(text, ensure_ascii=False).encode("utf-8", "surrogatepass")) - 2 for text in texts) > limit


def at_most_bytes(limit: int, what: str, advice: str = SOME_COUNT_MORE) -> BeforeValidator:
    """
    For a text, or a list of texts that count together. `what` is like "The description". It comes before the type's
    own checks, whose words name no field, and leaves what is no text to them.
    """

    def check(value: object) -> object:
        texts = [text for text in (value if isinstance(value, list) else [value]) if isinstance(text, str)]
        if takes_more_than(limit, texts):
            raise PydanticCustomError("too_long", f"{what} can have at most {limit:,} characters. {advice}")
        return value

    return BeforeValidator(check)


def no_longer_than(limit: int, refusal: str) -> BeforeValidator:
    """For a list, or a text whose characters count: its max_length, refused in these words."""

    def check(value: object) -> object:
        if isinstance(value, list | str) and len(value) > limit:
            raise PydanticCustomError("too_long", refusal)
        return value

    return BeforeValidator(check)


# A product's, for the API (schemas/product.py) and the CSV import (services/products/import_service.py). The
# max_length is for the API's documentation, and refuses half of a character pair, which cannot be stored.
Description = Annotated[str, StringConstraints(max_length=100_000), at_most_bytes(100_000, "The description")]
# An address is that long when it holds the picture itself ("data:image/png;base64,..."), or many addresses.
ImageUrl = Annotated[
    str,
    StringConstraints(max_length=8_000),
    at_most_bytes(8_000, "The image URL", "Use a link to one picture, not the picture itself."),
]
