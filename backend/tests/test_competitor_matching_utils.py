# backend/tests/test_competitor_matching_utils.py
"""
Tests for competitor_matching/utils.py — pure utility functions.

Covers:
- extract_domain, get_merchant_name, get_merchant_reliability, is_marketplace, is_skip_domain
- parse_price, extract_money_from_text, _is_valid_price
- calculate_text_similarity, calculate_keyword_match, _tokenize
- build_shopping_query, clean_product_title

Total: ~55 tests
"""

import sys
from decimal import Decimal
from unittest.mock import MagicMock

import pytest

for mod in ["db.session"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()


from services.competitor_matching.utils import (
    _is_valid_price,
    _tokenize,
    build_shopping_query,
    calculate_keyword_match,
    calculate_text_similarity,
    clean_product_title,
    extract_domain,
    extract_money_from_text,
    get_merchant_name,
    get_merchant_reliability,
    is_marketplace,
    is_skip_domain,
    parse_price,
)

# ============================================================
# 1. extract_domain
# ============================================================


class TestExtractDomain:
    def test_simple_url(self):
        assert extract_domain("https://amazon.com/dp/B09V3KXJPB") == "amazon.com"

    def test_strips_www(self):
        assert extract_domain("https://www.amazon.com/product") == "amazon.com"

    def test_preserves_subdomain(self):
        assert extract_domain("http://shop.walmart.com/product/123") == "shop.walmart.com"

    def test_lowercases(self):
        assert extract_domain("https://WWW.Amazon.COM/path") == "amazon.com"

    def test_empty_url(self):
        assert extract_domain("") == ""

    def test_none_safe(self):
        # None should return empty or handle gracefully
        assert extract_domain(None) == ""

    def test_invalid_url(self):
        assert extract_domain("not-a-url") == ""


# ============================================================
# 2. get_merchant_name
# ============================================================


class TestGetMerchantName:
    def test_known_merchant(self):
        assert get_merchant_name("amazon.com") == "Amazon"

    def test_known_merchant_walmart(self):
        assert get_merchant_name("walmart.com") == "Walmart"

    def test_unknown_merchant_formatted(self):
        result = get_merchant_name("cool-gadgets.com")
        assert result == "Cool Gadgets"

    def test_empty_domain(self):
        assert get_merchant_name("") == "Unknown"


# ============================================================
# 3. get_merchant_reliability
# ============================================================


class TestGetMerchantReliability:
    def test_known_high_reliability(self):
        assert get_merchant_reliability("amazon.com") == 0.95

    def test_known_lower_reliability(self):
        assert get_merchant_reliability("wish.com") == 0.60

    def test_unknown_merchant(self):
        assert get_merchant_reliability("randomshop.com") == 0.5

    def test_empty_domain(self):
        assert get_merchant_reliability("") == 0.3


# ============================================================
# 4. is_marketplace
# ============================================================


class TestIsMarketplace:
    def test_marketplace_true(self):
        assert is_marketplace("amazon.com") is True
        assert is_marketplace("ebay.com") is True

    def test_marketplace_false(self):
        assert is_marketplace("walmart.com") is False
        assert is_marketplace("bestbuy.com") is False

    def test_unknown_merchant(self):
        assert is_marketplace("randomshop.com") is False


# ============================================================
# 5. is_skip_domain
# ============================================================


class TestIsSkipDomain:
    def test_search_engines(self):
        assert is_skip_domain("google.com") is True
        assert is_skip_domain("bing.com") is True

    def test_social_media(self):
        assert is_skip_domain("facebook.com") is True
        assert is_skip_domain("reddit.com") is True

    def test_valid_merchant(self):
        assert is_skip_domain("amazon.com") is False

    def test_unknown_domain(self):
        assert is_skip_domain("myshop.com") is False


# ============================================================
# 6. parse_price
# ============================================================


class TestParsePrice:
    def test_integer(self):
        assert parse_price(100) == Decimal("100")

    def test_float(self):
        assert parse_price(99.99) == Decimal("99.99")

    def test_string_dollar(self):
        assert parse_price("$1,234.56") == Decimal("1234.56")

    def test_string_plain(self):
        assert parse_price("49.99") == Decimal("49.99")

    def test_decimal_passthrough(self):
        assert parse_price(Decimal("29.99")) == Decimal("29.99")

    def test_none(self):
        assert parse_price(None) is None

    def test_invalid_string(self):
        assert parse_price("invalid") is None

    def test_zero_price_rejected(self):
        assert parse_price(0) is None

    def test_negative_price_rejected(self):
        assert parse_price(-10) is None

    def test_too_high_price_rejected(self):
        assert parse_price(200000) is None
        assert parse_price("$200,000.00") is None

    @pytest.mark.parametrize(
        ("text", "price"),
        [("29,99 €", "29.99"), ("1.299,00 €", "1299.00"), ("1 299,00 kr", "1299.00"), ("CHF 1'299.00", "1299.00")],
    )
    def test_prices_outside_the_us(self, text, price):
        """BUG-624: they were 2999, 1.299 and 1 (and none for the last)."""
        assert parse_price(text) == Decimal(price)


# ============================================================
# 7. extract_money_from_text
# ============================================================


def extract_price_from_text(text):
    money = extract_money_from_text(text)
    return money.amount if money else None


def test_the_currency_comes_with_the_price():
    texts = ("Now €29.99, was €35.00", "C$ 45 with shipping", "only $19.99", "no price here")
    found = [extract_money_from_text(text) for text in texts]
    assert [money and money.currency for money in found] == ["EUR", "CAD", None, None]
    assert found[1].amount == 45


class TestExtractPriceFromText:
    def test_dollar_sign(self):
        assert extract_price_from_text("$49.99") == Decimal("49.99")

    def test_dollar_with_comma(self):
        assert extract_price_from_text("$1,299.00") == Decimal("1299.00")

    def test_dollar_with_space(self):
        assert extract_price_from_text("$ 29.99") == Decimal("29.99")

    def test_usd_suffix(self):
        assert extract_price_from_text("199.99 USD") == Decimal("199.99")

    def test_euro_format(self):
        result = extract_price_from_text("€1.234,56")
        assert result == Decimal("1234.56")

    def test_gbp(self):
        assert extract_price_from_text("£49.99") == Decimal("49.99")

    def test_price_label(self):
        assert extract_price_from_text("Price: $99.99") == Decimal("99.99")

    def test_empty_string(self):
        assert extract_price_from_text("") is None

    def test_none(self):
        assert extract_price_from_text(None) is None

    def test_no_price_found(self):
        assert extract_price_from_text("no price here") is None

    @pytest.mark.parametrize(
        ("snippet", "price"),
        [
            ("Widget Pro 3000 jetzt für 29,99 € kaufen. 14 Tage Rückgabe", "29.99"),
            ("Widget für 1.299,00 €, inkl. 19 % MwSt.", "1299.00"),
            ("Only $49.99 - save $10.00 on 3 widgets", "49.99"),
            ("iPhone 15 €999", "999"),
            ("Free shipping over $0.00. Now $24.50", "24.50"),
        ],
    )
    def test_a_search_result(self, snippet, price):
        """BUG-624: a decimal comma was taken for a thousands separator."""
        assert extract_price_from_text(snippet) == Decimal(price)

    @pytest.mark.parametrize("snippet", ["The 2026 edition, 1,50 m long", "4.5 stars from 1,234 reviews"])
    def test_a_search_result_without_a_price(self, snippet):
        assert extract_price_from_text(snippet) is None

    @pytest.mark.parametrize(
        "snippet",
        [
            "Widget 1 299,00 kr hos Elgiganten",
            "Widget 1 299 zł",
            "Widget 15 999 € delivered",
            "Widget kr 1 299,- på lager",
        ],
    )
    def test_a_price_split_by_a_plain_space_is_none(self, snippet):
        """Review of BUG-624: the last group (299.00, 299, 999) or the first (1) was taken for the
        price, 77 to 99 % too low. Whether the space stands between thousands is unknown."""
        assert extract_price_from_text(snippet) is None


# ============================================================
# 8. _is_valid_price
# ============================================================


class TestIsValidPrice:
    def test_valid_range(self):
        assert _is_valid_price(Decimal("0.01")) is True
        assert _is_valid_price(Decimal("100000")) is True
        assert _is_valid_price(Decimal("49.99")) is True

    def test_below_minimum(self):
        assert _is_valid_price(Decimal("0.00")) is False
        assert _is_valid_price(Decimal("-1")) is False

    def test_above_maximum(self):
        assert _is_valid_price(Decimal("100001")) is False


# ============================================================
# 9. calculate_text_similarity
# ============================================================


class TestCalculateTextSimilarity:
    def test_identical_texts(self):
        assert calculate_text_similarity("hello world", "hello world") == 1.0

    def test_no_overlap(self):
        assert calculate_text_similarity("apple banana", "cherry grape") == 0.0

    def test_partial_overlap(self):
        result = calculate_text_similarity("apple banana cherry", "apple cherry grape")
        assert 0.0 < result < 1.0

    def test_empty_text1(self):
        assert calculate_text_similarity("", "hello") == 0.0

    def test_empty_text2(self):
        assert calculate_text_similarity("hello", "") == 0.0

    def test_case_insensitive(self):
        assert calculate_text_similarity("Hello World", "hello world") == 1.0


# ============================================================
# 10. calculate_keyword_match
# ============================================================


class TestCalculateKeywordMatch:
    def test_all_keywords_match(self):
        assert calculate_keyword_match("apple banana cherry", ["apple", "banana"]) == 1.0

    def test_no_keywords_match(self):
        assert calculate_keyword_match("apple banana", ["cherry", "grape"]) == 0.0

    def test_partial_match(self):
        assert calculate_keyword_match("apple banana", ["apple", "grape"]) == 0.5

    def test_empty_text(self):
        assert calculate_keyword_match("", ["apple"]) == 0.0

    def test_empty_keywords(self):
        assert calculate_keyword_match("apple", []) == 0.0

    def test_case_insensitive(self):
        assert calculate_keyword_match("Apple Banana", ["apple", "banana"]) == 1.0


# ============================================================
# 11. _tokenize
# ============================================================


class TestTokenize:
    def test_basic_tokenization(self):
        tokens = _tokenize("Hello World 2024")
        assert "hello" in tokens
        assert "world" in tokens
        assert "2024" in tokens

    def test_removes_stop_words(self):
        tokens = _tokenize("the quick fox and the lazy dog")
        assert "the" not in tokens
        assert "and" not in tokens

    def test_removes_single_char(self):
        tokens = _tokenize("I am a test")
        # "I" and "a" are single chars, removed
        assert "am" in tokens
        assert "test" in tokens

    def test_empty_string(self):
        assert _tokenize("") == []


# ============================================================
# 12. build_shopping_query
# ============================================================


class TestBuildShoppingQuery:
    def test_name_only(self):
        assert build_shopping_query("iPhone 15 Pro") == "iPhone 15 Pro"

    def test_with_keywords(self):
        result = build_shopping_query("iPhone 15", keywords=["case", "cover"])
        assert "iPhone 15" in result
        assert "case" in result
        assert "cover" in result

    def test_dedupes_keywords_in_name(self):
        result = build_shopping_query("iPhone 15 Pro", keywords=["iphone", "case"])
        assert result.count("iphone") <= 1 or "iphone" not in result.lower().split()
        assert "case" in result

    def test_max_3_extra_keywords(self):
        result = build_shopping_query("Widget", keywords=["a", "b", "c", "d", "e"])
        parts = result.split()
        # Widget + max 3 keywords = 4 parts max
        assert len(parts) <= 4

    def test_include_buy(self):
        result = build_shopping_query("Widget", include_buy=True)
        assert "buy" in result

    def test_strips_whitespace(self):
        result = build_shopping_query("  iPhone 15  ")
        assert result == "iPhone 15"


# ============================================================
# 13. clean_product_title
# ============================================================


class TestCleanProductTitle:
    def test_removes_free_shipping(self):
        assert "FREE SHIPPING" not in clean_product_title("Widget Pro FREE SHIPPING")

    def test_removes_sale(self):
        assert "SALE" not in clean_product_title("Widget Pro SALE Now")

    def test_removes_percent_off(self):
        assert "50% OFF" not in clean_product_title("Widget Pro 50% OFF")

    def test_removes_pipe_suffix(self):
        result = clean_product_title("Widget Pro | Best Deals Store")
        assert "|" not in result
        assert "Best Deals" not in result

    def test_empty_string(self):
        assert clean_product_title("") == ""

    def test_cleans_whitespace(self):
        result = clean_product_title("Widget   Pro    Max")
        assert "  " not in result
