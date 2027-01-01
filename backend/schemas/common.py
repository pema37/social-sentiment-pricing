# backend/schemas/common.py

from decimal import Decimal
from typing import Generic, TypeVar

from fastapi import Query
from pydantic import BaseModel, BeforeValidator, ConfigDict, field_validator

T = TypeVar("T")

# The most decimal places a NUMERIC column holds; a number with more of them failed at the commit (503).
MAX_DECIMAL_PLACES = 16_383


class StoredNumbers(BaseModel):
    """A request whose numbers go into NUMERIC columns: one with more decimal places than those hold is refused."""

    @field_validator("*")
    @classmethod
    def _fits_its_column(cls, value: object) -> object:
        """Not by Field(decimal_places=...), which does not count zeros at the end: the column does."""
        if isinstance(value, Decimal):
            exponent = value.as_tuple().exponent
            if isinstance(exponent, int) and -exponent > MAX_DECIMAL_PLACES:
                raise ValueError(f"Use at most {MAX_DECIMAL_PLACES} decimal places")
        return value


def at_most(count: int) -> BeforeValidator:
    """
    For a dictionary in a request: more than `count` entries are refused before any of them is looked at.
    pydantic looks at max_length after all of them, and collects an error for each wrong one (BUG-362). A list
    needs none of this: it stops at its max_length, or at the first wrong item with fail_fast=True.
    """

    def check(value: object) -> object:
        if isinstance(value, dict) and len(value) > count:
            raise ValueError(f"At most {count} entries, not {len(value)}")
        return value

    return BeforeValidator(check)


class PaginatedResponse(BaseModel, Generic[T]):
    """Generic paginated response wrapper."""

    model_config = ConfigDict(from_attributes=True)
    items: list[T]
    total: int
    page: int
    page_size: int
    total_pages: int


class PaginationParams:
    """Dependency for pagination query parameters."""

    def __init__(
        self,
        page: int = Query(1, ge=1, le=1_000_000, description="Page number"),
        page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    ):
        self.page = page
        self.page_size = page_size
        self.offset = (page - 1) * page_size
