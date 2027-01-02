"""
BUG-624: prices written with a decimal comma, or with spaces or apostrophes between thousands, were
misread. The competitor scraper, the search results and the screenshot analysis each took the comma
for a thousands separator: "29,99 €" was 2999, "1.299,00 €" was 1.299 and "1 299,00 kr" was 1.

services/price_text.py is the one reader now. It is pure: no stand-ins here.
"""

import random
import re
import time
from decimal import Decimal, InvalidOperation

import pytest

from services import price_text
from services.price_text import (
    currency_in_label,
    money_in_prose,
    price_alone,
    price_in_data,
    price_in_label,
    prices_in_prose,
)

NBSP, THIN, NARROW = "\u00a0", "\u2009", "\u202f"


def price_in_prose(text: str) -> Decimal | None:
    return next(prices_in_prose(text), None)


def amount(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


class TestAPriceElement:
    """price_in_label: a text that is a price."""

    @pytest.mark.parametrize(
        ("text", "price"),
        [
            # As before
            ("$29.99", "29.99"),
            ("$1,234.56", "1234.56"),
            ("$12,345,678.90", "12345678.90"),
            ("$50", "50"),
            ("29.99", "29.99"),
            ("29.99 USD", "29.99"),
            ("USD 29.99", "29.99"),
            ("From £12.50", "12.50"),
            ("$24.99 - $39.99", "24.99"),
            ("$49.99$39.99", "49.99"),
            # A decimal comma
            ("29,99 €", "29.99"),
            ("€29,99", "29.99"),
            ("€ 29,99", "29.99"),
            ("29,99", "29.99"),
            ("9,9", "9.9"),
            ("0,999", "0.999"),
            ("29,99 $", "29.99"),
            ("49,99 zł", "49.99"),
            # Both separators
            ("1.299,00 €", "1299.00"),
            ("R$ 1.299,90", "1299.90"),
            ("1.234.567,89", "1234567.89"),
            # Thousands without decimals
            ("1.299 €", "1299"),
            ("1,299 €", "1299"),
            ("1.299.000 ₫", "1299000"),
            ("₹1,29,999", "129999"),
            ("Rs.1,29,999.00", "129999.00"),
            ("1.299,- €", "1299"),
            ("29,-", "29"),
            # Spaces and apostrophes between thousands
            ("1 299,00 kr", "1299.00"),
            ("Från 1 299 kr", "1299"),
            (f"1{NBSP}299,00{NBSP}kr", "1299.00"),
            (f"1{NARROW}299,00{NARROW}€", "1299.00"),
            (f"12{THIN}345,60 €", "12345.60"),
            ("CHF 1'299.00", "1299.00"),
            ("CHF 1\u2019299.\u2013", "1299"),
            # A currency's name or code that touches the number
            ("EUR29.99", "29.99"),
            ("29.99EUR", "29.99"),
            ("kr299", "299"),
            ("299 kr.", "299"),
            # The price is the number beside the currency, the first of two alike
            ("-20% 39,99 €", "39.99"),
            ("29,99 € 39,99 €", "29.99"),
            ("29,99€39,99€", "29.99"),
            ("€29,99€39,99", "29.99"),
            ("2024 999 €", "999"),
            ("€\n                    29,99", "29.99"),
            # A dinar has a thousand parts
            ("12.500 KWD", "12.500"),
            ("KWD 12.500", "12.500"),
            # ... and so has a rial of Oman, written as the Gulf's stores write them (review of BUG-624:
            # these were read 1000 times too high)
            ("KD 12.500", "12.500"),
            ("KD12.500", "12.500"),
            ("12.500 KD", "12.500"),
            ("BD 1.250", "1.250"),
            ("JD 3.500", "3.500"),
            ("RO 2.750", "2.750"),
            ("R.O. 2.750", "2.750"),
            ("12.500 د.ك", "12.500"),
            ("د.ك 12.500", "12.500"),
            ("1.250 د.ب", "1.250"),
            ("3.500 د.\u0627", "3.500"),  # alef
            ("3.500 د.أ", "3.500"),
            ("2.750 ر.ع.", "2.750"),
            ("12.500 ع.د", "12.500"),
            ("12.500 د.ع", "12.500"),
            ("KD 1,250.500", "1250.500"),
            # Not a dinar
            ("KDE 1.299", "1299"),
            ("1.299 BDX", "1299"),
            ("PRO 1.299", "1299"),
            # A trailing run of decimals, as Magento writes them
            ("29.990000", "29.990000"),
            ("1299.000000", "1299.000000"),
            # Not a price
            ("", None),
            ("no price here", None),
            ("12.05.2026", None),
            ("192.168.0.1", None),
            ("1.2.3", None),
        ],
    )
    def test_it_is_read(self, text, price):
        assert price_in_label(text) == amount(price)

    def test_a_number_longer_than_a_price_is_none(self):
        assert price_text.MAX_PRICE_DIGITS == 32
        assert price_in_label("$" + "9" * 32) == Decimal("9" * 32)
        assert price_in_label("$" + "9" * 33) is None
        assert price_in_label("$" + "9" * 31 + ".99") is None


class TestTheCurrency:
    """BUG-625: the one that the text beside the price names, when it names just one."""

    @pytest.mark.parametrize(
        ("text", "currency"),
        [
            *[(text, "EUR") for text in ("29,99 €", "€29.99", "EUR 29.99", "20 euros", "Was €35.00 Now €29.99")],
            *[
                (text, "CAD")
                for text in ("C$29.99", "CA$ 29.99", "CDN$29.99", "CAD $29.99", "$29.99 CAD", "29.99$ CAD")
            ],
            *[(text, "USD") for text in ("US $29.99", "US$29.99", "29.99 USD", "USD29.99")],
            *[("A$29.99", "AUD"), ("R$ 29,99", "BRL"), ("S$45", "SGD"), ("HK$ 300", "HKD"), ("MX$ 350", "MXN")],
            *[("£29.99", "GBP"), ("₹1,299", "INR"), ("CHF 1'299.00", "CHF"), ("1 299,00 zł", "PLN")],
            *[("1 299 Kč", "CZK"), ("12 990 Ft", "HUF"), ("12.500 KWD", "KWD")],
            # Of two prices, the one that is read
            ("£29.99 / €34.99", "GBP"),
            # Several countries' signs, or none
            *[(text, None) for text in ("$29.99", "1 299 kr", "¥1,299", "Rs. 1,299", "29.99", "", "no price")],
            # Letters that are no currency's
            *[(text, None) for text in ("A $29.99 mug", "PLUS$29.99", "XYZ 29.99")],
            # Two currencies beside one number
            ("EUR 29.99 USD", None),
            # A sign decides: these were forints, soles and liras (2026-12-24)
            *[(text, None) for text in ("HDMI Cable 10 Ft $12.99", "$19.99 Ft Lauderdale", "BIC GEL PEN $1.99")],
            *[(text, None) for text in ("TRY $5.00 sample", "$29.99 PEN set", "MAD $29.99")],
            *[("Cable 6 Ft €8.99", "EUR"), ("£1.99 PEN set", "GBP"), ("PEN $1.99 CAD", "CAD")],
            *[("JPY ¥2,980", "JPY"), ("¥20 CNY", "CNY"), ("¥20 USD", None)],
            # What stands before the next number is that one's ("$29.99 €27.99" was 29.99 euros)
            *[(text, None) for text in ("$29.99 €27.99 £24.99", "$29.99 £24.99", "$29.99 EUR 27.99")],
            *[("$29.99 CAD $40.50", None), ("US $29.99 €27.99", "USD"), ("29,99 € 24,99 €", "EUR")],
        ],
    )
    def test_it_is_named(self, text, currency):
        assert currency_in_label(text) == currency

    def test_in_a_sentence(self):
        found = list(money_in_prose("Was 1.299,00 €, now C$999.00"))
        assert found == [(Decimal("999.00"), "CAD"), (Decimal("1299.00"), "EUR")]

    @pytest.mark.parametrize(
        ("text", "found"),
        [
            # "Ft" is feet in a title: it was a price of 10 forints
            ("HDMI Cable 10 Ft, braided", []),
            ("Ethernet Cable 1,000 Ft", []),
            ("Cable 6 Ft 100 Pack", []),
            ("USB-C Cable 6 Ft - 8,99 €", [("8.99", "EUR")]),
            ("Rope 50 Ft $12.99", [("12.99", None)]),
            ("$12.99 Ft Lauderdale", [("12.99", None)]),
            # ... and the forint after thousands as Hungary writes them
            ("Kábel 8.990 Ft", [("8990", "HUF")]),
            (f"Kábel 12{NBSP}990 Ft", [("12990", "HUF")]),
        ],
    )
    def test_feet_are_no_forints(self, text, found):
        assert list(money_in_prose(text)) == [(Decimal(price), currency) for price, currency in found]


@pytest.mark.parametrize(
    ("one", "other", "comparable"),
    [
        *[("CAD", "CAD", True), ("cad", " CAD ", True), ("CAD", "USD", False)],
        *[(unknown, "CAD", True) for unknown in ("", None, "$")],
        ("", "", True),
    ],
)
def test_prices_are_compared_unless_their_currencies_are_known_to_differ(one, other, comparable):
    assert price_text.can_be_compared(one, other) is comparable
    assert price_text.can_be_compared(other, one) is comparable


class TestDataForMachines:
    """price_in_data: JSON-LD and attributes. schema.org: "." is the decimal point."""

    @pytest.mark.parametrize(
        ("text", "price"),
        [
            ("29.99", "29.99"),
            ("1299", "1299"),
            ("12.500", "12.500"),
            ("1299.000000", "1299.000000"),
            # Shops write these there too
            ("29,99", "29.99"),
            ("1.299,00", "1299.00"),
            ("1,299.00", "1299.00"),
            ("1,299", "1299"),
            ("$1,299.00", "1299.00"),
        ],
    )
    def test_it_is_read(self, text, price):
        assert price_in_data(text) == amount(price)


class TestNothingButAPrice:
    """price_alone: a cell of a product list, a price in a model's answer."""

    @pytest.mark.parametrize(
        ("text", "price"),
        [
            ("29.99", "29.99"),
            (" 29.99 ", "29.99"),
            ("29,99", "29.99"),
            ("$1,234.56", "1234.56"),
            ("1.299,00 €", "1299.00"),
            (f"1{NBSP}299,00{NBSP}€", "1299.00"),
            ("1 299,00 kr.", "1299.00"),
            ("CHF 1'299.00", "1299.00"),
            ("US$29.99", "29.99"),
            ("US $29.99", "29.99"),
            ("CAD $29.99", "29.99"),
            ("$29.99 CAD", "29.99"),
            ("29.99 US$", "29.99"),
            ("RM 29.90", "29.90"),
            ("S/ 29.90", "29.90"),
            ("29,99 euros", "29.99"),
            ("1,299", "1299"),
            ("1.299", "1.299"),  # a spreadsheet's and a model's "." is the decimal point
            ("0", "0"),
        ],
    )
    def test_it_is_read(self, text, price):
        assert price_alone(text) == Decimal(price)

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "free",
            "€",
            "about 29.99",
            "29.99 each",
            "$24.99 - $39.99",
            "$24.99 $39.99",
            "20-30",
            "-5",
            "$-5",
            "(5.00)",
            "10%",
            "1.2.3",
            "2026-12-21",
            "1e5",
            "9" * 33,
        ],
    )
    def test_anything_else_is_none(self, text):
        assert price_alone(text) is None

    @pytest.mark.parametrize("text", ["9" * 65_536, "9 " * 32_768, " " * 65_536 + "x", "a" * 65_536, "$" * 65_536])
    def test_the_time_is_linear(self, text):
        started = time.thread_time()
        assert price_alone(text) is None
        assert time.thread_time() - started < 0.5


class TestASentence:
    """prices_in_prose: a sentence or a title holds numbers that are no price."""

    @pytest.mark.parametrize(
        ("text", "price"),
        [
            # As before
            ("$49.99", "49.99"),
            ("$ 29.99", "29.99"),
            ("199.99 USD", "199.99"),
            ("only 199.99 dollars", "199.99"),
            ("€1.234,56", "1234.56"),
            ("£49.99", "49.99"),
            ("CAD $29.99", "29.99"),
            ("Price: $99.99", "99.99"),
            ("PRICE: 45", "45"),
            ("was 45.99 today", "45.99"),
            # A decimal comma
            ("Galaxy S24 ab 899,00 € kaufen", "899.00"),
            (f"nur 1{NBSP}299,00{NBSP}€ statt", "1299.00"),
            # The model number is not the price, nor the first part of it
            ("iPhone 15 €999", "999"),
            ("iPhone 15 $ 799", "799"),
            ("2024 999 €", "999"),
            # A plain space may stand between thousands ("1 299 kr") or between a model number and the
            # price ("iPhone 15 999 €"): the text cannot tell, so no price rather than a part of one
            # (review of BUG-624: 299.00, 299 and 999 were read, 77 to 93 % too low).
            ("iPhone 15 999 € neu", None),
            ("Widget 1 299,00 kr hos Elgiganten", None),
            ("Widget 1 299 zł", None),
            ("Widget 15 999 € delivered", None),
            ("Widget kr 1 299,- på lager", None),
            ("Widget € 1 299", None),
            ("Shampoo € 5 500ml", "5"),
            ("Widget 1 299,00 kr, now 999,00 kr", "999.00"),
            (f"Widget 1{NBSP}299,00 kr", "1299.00"),
            # No price
            ("Kabel 1,50 m lang", None),
            ("Rated 4.5 by 1,234 users", None),
            ("Lens 45.99mm", None),
            ("no price here", None),
        ],
    )
    def test_the_likeliest_price_comes_first(self, text, price):
        assert price_in_prose(text) == amount(price)

    def test_the_others_follow(self):
        assert list(prices_in_prose("Was 1.299,00 €, now 999,00 €")) == [Decimal("1299.00"), Decimal("999.00")]


# How shops write an amount: (between thousands, before the decimals, text around it).
STYLES = {
    "en-US": (",", ".", "${}"),
    "en-GB": (",", ".", "£{}"),
    "de-DE": (".", ",", "{} €"),
    "fr-FR": (NARROW, ",", "{}" + NBSP + "€"),
    "sv-SE": (NBSP, ",", "{} kr"),
    "de-CH": ("\u2019", ".", "CHF {}"),
    "pt-BR": (".", ",", "R$ {}"),
    "pl-PL": (NBSP, ",", "{} zł"),
}


class TestRoundTrip:
    @pytest.mark.parametrize("style", STYLES)
    def test_every_amount_is_read_as_it_was_written(self, style):
        thousands, decimal, around = STYLES[style]
        generator = random.Random(style)
        for _ in range(2_000):
            value = Decimal(generator.randint(1, 10 ** generator.randint(2, 9))) / 100
            written = around.format(f"{value:,.2f}".translate({ord(","): thousands, ord("."): decimal}))
            assert price_in_label(written) == value, written
            assert price_in_prose(written) == value, written
            whole = Decimal(int(value) + 1)
            written = around.format(f"{whole:,}".replace(",", thousands))
            assert price_in_label(written) == whole, written

    def test_texts_in_us_style_are_read_as_before(self):
        """The scraper's reader until BUG-624, on texts without the spellings it misread."""
        old_patterns = [r"\$[\d,]+\.?\d*", r"[\d,]+\.?\d*\s*(?:USD|usd)", r"USD\s*[\d,]+\.?\d*", r"[\d,]+\.?\d*"]

        def before(text: str) -> Decimal | None:
            for pattern in old_patterns:
                match = re.search(pattern, text)
                if match:
                    try:
                        return Decimal(re.sub(r"[^\d.]", "", match.group()))
                    except InvalidOperation:
                        continue
            return None

        generator = random.Random(20261221)
        words = ["Now", "only", "Sale", "price", "was", "each", "-", "/", ":", "(", ")", "Regular"]
        for _ in range(5_000):
            value = Decimal(generator.randint(1, 10 ** generator.randint(2, 9))) / 100
            number = generator.choice([f"{value:,.2f}", f"{value:.2f}", f"{int(value) + 1:,}", f"{int(value) + 1}"])
            price = generator.choice(["${}", "{} USD", "USD {}", "{}"]).format(number)
            text = " ".join([*generator.sample(words, 2), price, *generator.sample(words, 2)])
            assert price_in_label(text) == before(text), text


class TestHostileTexts:
    @pytest.mark.parametrize(
        "text",
        [
            "1" * 65_536,
            "1," * 32_768,
            "1 " * 32_768,
            "1 234 " * 10_000,
            "1 234" + " 234" * 16_000,
            "$" * 65_536,
            "€ " * 32_768,
            "1 €" * 20_000,
            "1.2.3 " * 10_000,
            "9" * 30_000 + "." + "9" * 30_000,
            "1" + " " * 65_000 + "x",
            "kr 1 " * 13_000,
        ],
        ids=lambda text: repr(text[:8]),
    )
    def test_the_time_is_linear(self, text):
        started = time.thread_time()
        price_in_label(text)
        price_in_data(text)
        list(prices_in_prose(text))
        assert time.thread_time() - started < 0.5  # about 0.03 s

    def test_only_the_first_numbers_count(self):
        limit = price_text.MAX_NUMBERS
        assert price_in_label("1.2.3 " * (limit - 1) + "$5.00") == Decimal("5.00")
        assert price_in_label("1.2.3 " * limit + "$5.00") is None


@pytest.mark.parametrize(
    ("amount", "currency", "text"),
    [
        (Decimal("1234.5"), "CAD", "1,234.50 CAD"),
        (Decimal("1234.5"), "USD", "$1,234.50"),
        (19.999, "eur", "20.00 EUR"),
        *[(Decimal("20"), unknown, "$20.00") for unknown in (None, "", "€")],  # as before BUG-687
    ],
)
def test_an_amount_for_people_names_its_currency(amount, currency, text):
    assert price_text.amount_text(amount, currency) == text


def test_an_amount_for_people_without_its_decimals():
    assert price_text.amount_text(Decimal("12400.40"), "JPY", decimals=0) == "12,400 JPY"
