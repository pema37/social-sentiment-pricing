"""
Reads a price written for people: "$1,234.56", "29,99 €", "1.299,00 €", "1 299 kr", "CHF 1'299.00".

The one reader for the price in a competitor's page, in a search result, in a screenshot, in a
model's answer and in an imported product list. Each had a rule of its own that took the comma for a
thousands separator (BUG-624): "29,99 €" was read as 2999, "1.299,00 €" as 1.299 and "1 299,00 kr"
as 1.

Which number of a text is the price: the one beside a currency, a dollar first; one that touches
its currency before one with a space between ("iPhone 15 €999"); of two alike the first.

Which separator is the decimal one:
  * of two kinds, the last: "1,299.00", "1.299,00", "1 299,00", "1'299.00";
  * never one that comes twice: "1.299.000", "1,29,999";
  * a single "," or ".", unless it can stand between thousands (one to three digits before it, not
    starting with 0, and exactly three after): "29,99", "0,999" and "1299.000" have decimals,
    "1,299" and "1.299" are 1299. In data for machines a "." is always the decimal point
    (schema.org), and so it is beside a currency with three decimals ("12.500 KWD").

Which currency it is in (BUG-625): the one written beside that number, when it is only one country's
or one union's: "€", "C$", "CAD", not "$", "kr" or "¥". A sign decides: the words beside it are none
in "Cable 6 Ft $8.99" and "GEL PEN $1.99" (2026-12-24: read as forint and Peruvian sol).

The time is linear in the text, whatever it holds: its numbers are found in one pass that never goes
back into one (possessive quantifiers), the first MAX_NUMBERS of them count, and only a few
characters on each side of a number are looked at.
"""

import re
from collections.abc import Callable, Iterator
from decimal import Decimal
from itertools import islice
from typing import NamedTuple

# A number with more digits is not a price.
MAX_PRICE_DIGITS = 32
# How many numbers of a text are looked at.
MAX_NUMBERS = 200
# How far from a number its currency is looked for, the white space of a page's source included.
NEAR = 40

# What stands between thousands besides "." and ",": the no-break (U+00A0), thin (U+2009) and narrow
# no-break (U+202F) spaces, "'" and the right single quotation mark (U+2019). In a text that is only
# a price a plain space does too; in a sentence it also stands between two numbers
# ("iPhone 15 999 €").
_MARKS = r"\xa0\u2009\u202f'\u2019"

_SIGN = "[$€£¥₹₩₽₺₫₴₪฿₱₦₡₲₸]"
_CODES = (
    r"USD|EUR|GBP|CHF|SEK|NOK|DKK|ISK|PLN|CZK|HUF|RON|BGN|TRY|UAH|RUB|JPY|CNY|KRW|INR|IDR|VND|THB|PHP|MYR"
    r"|AUD|CAD|NZD|SGD|HKD|TWD|BRL|MXN|COP|CLP|ARS|PEN|ZAR|NGN|EGP|MAD|ILS|AED|SAR|QAR"
    r"|BHD|IQD|JOD|KWD|LYD|OMR|TND"
)
_WORDS = r"[Ee]uros?|[Kk]r|KR|zł|Kč|[Ll]ei|Rs"
# "Ft" is the forint only after a number: before one it is the feet of the number before that.
_CURRENCY_BEFORE = re.compile(rf"(?:{_SIGN}|(?<![A-Za-z])(?:{_CODES}|{_WORDS})(?![A-Za-z])\.?)(\s*)\Z")
_CURRENCY_AFTER = re.compile(rf"(\s*)(?:{_SIGN}|(?<![A-Za-z])(?:{_CODES}|{_WORDS}|Ft)(?![A-Za-z])\.?)")
# What names one currency beside a number.
_NAMES = {
    **{"€": "EUR", "£": "GBP", "₹": "INR", "₩": "KRW", "₽": "RUB", "₺": "TRY", "₫": "VND", "₴": "UAH"},
    **{"₪": "ILS", "฿": "THB", "₱": "PHP", "₦": "NGN", "₡": "CRC", "₲": "PYG", "₸": "KZT"},
    **{"euro": "EUR", "euros": "EUR", "zł": "PLN", "kč": "CZK", "ft": "HUF"},
    **{"us": "USD", "ca": "CAD", "cdn": "CAD", "c": "CAD", "au": "AUD", "a": "AUD", "nz": "NZD", "hk": "HKD"},
    **{"sg": "SGD", "s": "SGD", "nt": "TWD", "mx": "MXN", "r": "BRL"},
}
# The signs that several countries write, and the currencies that a code or letters beside one can name
_SHARED_SIGNS = {
    "$": {"USD", "CAD", "AUD", "NZD", "SGD", "HKD", "TWD", "MXN", "COP", "CLP", "ARS", "BRL"},
    "¥": {"JPY", "CNY"},
}
# A sign before the number, with its letters or its code. One letter only without a space: "A $5 mug"
# is no Australian price.
_SIGN_BEFORE = re.compile(
    rf"(?:(?<![A-Za-z])(?:(US|CA|CDN|AU|NZ|HK|SG|NT|MX)\s?|(C|A|S|R)|({_CODES})\s*))?({_SIGN})\s*\Z"
)
_NAME_BEFORE = re.compile(rf"(?<![A-Za-z])({_CODES}|[Ee]uros?|zł|Kč)\.?\s*\Z")
_NAME = rf"({_CODES}|[Ee]uros?|zł|Kč|Ft)(?![A-Za-z])"
_NAME_AFTER = re.compile(rf"\s*({_SIGN})?\s*(?:{_NAME})?")
# The same after a number with a currency before it: what stands before the next number is that one's
# ("$29.99 €27.99").
_NAME_AFTER_ITS_OWN = re.compile(rf"\s*(?:({_SIGN})(?!\s*\d))?\s*(?:{_NAME}(?!\s*{_SIGN}?\s*\d))?")
_US_DOLLARS_BEFORE = re.compile(r"(?:USD|usd)\s*\Z")
_US_DOLLARS_AFTER = re.compile(r"\s*(?:USD|usd|[Dd]ollars?)\b")
_PRICE_LABEL_BEFORE = re.compile(r"price:?\s*\Z", re.IGNORECASE)
# The currencies whose smallest unit is a thousandth: their codes, and the signs the stores of the
# Gulf write ("KD 12.500", "12.500 د.ك"). A sign counts only beside a number: "BD" is also a Blu-ray.
_DINAR_SIGNS = r"KD|BD|JD|RO|R\.O\.|د\.ك|د\.ب|د\.[اأ]|ر\.ع\.?|ع\.د|د\.ع|د\.ت|د\.ل"
_LETTER = r"A-Za-z\u0600-\u06ff"
_THREE_DECIMALS = re.compile(
    r"(?<![A-Za-z])(?:BHD|IQD|JOD|KWD|LYD|OMR|TND)(?![A-Za-z])"
    rf"|(?<![{_LETTER}])(?:{_DINAR_SIGNS})\s?\d"
    rf"|\d\s?(?:{_DINAR_SIGNS})(?![{_LETTER}])"
)
# In a sentence a plain space stands between thousands ("1 299 kr") as often as between a model
# number and the price ("iPhone 15 999 €"): the group of three after one, and the number before
# one, may be only a part of the price.
_GROUP_BEFORE = re.compile(r"(?<![\d.,])\d{1,3} \Z")
_GROUP_AFTER = re.compile(r" \d{3}(?![\d%]|[^\W\d_])")
# "Ft" after a number: feet in a product's title ("HDMI Cable 10 Ft"), the forint only after thousands
# as Hungary writes them ("8.990 Ft").
_FEET_AFTER = re.compile(r"\s*Ft(?![A-Za-z])")
_FORINTS = re.compile(rf"\d[.{_MARKS}]\d{{3}}")


def _number(marks: str) -> str:
    """The pattern of a number: digits in groups of three with one of `marks` between them (five
    groups at most), or digits with "." and "," between them."""
    return rf"(?:\d{{1,3}}(?:[{marks}]\d{{3}}(?!\d)){{1,4}}+(?:[.,]\d++)?+|\d++(?:[.,]\d++)*+)"


_NOT_INSIDE_ONE = r"(?<!\d)(?<!\d[.,])"
_LABEL_NUMBERS = re.compile(_NOT_INSIDE_ONE + _number(" " + _MARKS))
_PROSE_NUMBERS = re.compile(_NOT_INSIDE_ONE + _number(_MARKS))

# A number with at most a currency on each side, whatever the currency: its sign, or up to three
# letters, or both ("US $29.90", "RM 29.90", "S/ 29.90", "1 299,00 kr.").
_BESIDE = rf"(?:(?:[^\W\d_]{{1,3}}\.?|[Ee]uros?|[Dd]ollars?|S/\.?)\s?)?{_SIGN}?"
_ALONE = re.compile(rf"{_BESIDE}\s?({_number(' ' + _MARKS)})\s?{_SIGN}?\s?{_BESIDE}")


class Money(NamedTuple):
    amount: Decimal
    currency: str | None  # ISO 4217; None when the text beside the amount does not name just one


def price_in_label(text: str) -> Decimal | None:
    """The price in a text that is one, with or without a currency: the text of a price element."""
    return next(_prices(text, _LABEL_NUMBERS, _rank), None)


def currency_in_label(text: str) -> str | None:
    """The currency of the price that price_in_label reads in `text`."""
    return next((money.currency for money in _moneys(text, _LABEL_NUMBERS, _rank)), None)


def currency_where_paid(text: str, paid_in: str | None) -> str | None:
    """
    The currency of a price label in a country that pays in `paid_in`: the one the label names, else `paid_in` for a
    number alone and for a sign that this currency writes too ("$49.99" in Canada). None when neither says it.
    """
    signs = re.findall(_SIGN, text)
    here = all(paid_in in _SHARED_SIGNS.get(sign, ()) for sign in signs) if signs else not text.strip(" 0123456789.,")
    return currency_in_label(text) or (paid_in if here else None)


def country_paying_in(currency: str | None) -> str | None:
    """
    A country that pays in this currency: a currency's code begins with its country's (ISO 4217). The largest one of
    the euro's; None for the other currencies of several countries ("XOF").
    """
    if currency == "EUR":
        return "DE"
    return currency[:2] if currency and not currency.startswith("X") else None


def currency_code(value: object) -> str | None:
    """The ISO 4217 code in a value written for machines, or None when it is none."""
    code = value.strip().upper() if isinstance(value, str) else ""
    return code if re.fullmatch("[A-Z]{3}", code) else None


def amount_text(amount: Decimal | float, currency: str | None, decimals: int = 2) -> str:
    """An amount for people: "1,234.50 CAD", and "$1,234.50" for US dollars and while the currency is not known."""
    number, code = f"{amount:,.{decimals}f}", currency_code(currency) or "USD"
    return f"${number}" if code == "USD" else f"{number} {code}"


def can_be_compared(currency: str | None, other: str | None) -> bool:
    """Whether two prices in these currencies can be compared: not when both are known and differ."""
    one, two = currency_code(currency), currency_code(other)
    return one is None or two is None or one == two


def price_in_data(text: str) -> Decimal | None:
    """The price in a value written for machines: JSON-LD, an attribute. A single "." is its decimal
    point, whatever follows: "12.500" is 12.5."""
    return next(_prices(text, _LABEL_NUMBERS, _rank, point=True), None)


def price_alone(text: str) -> Decimal | None:
    """The price in a text that must hold nothing else but its currency: a cell of a product list, a
    model's answer. A single "." is the decimal point, as in price_in_data."""
    match = _ALONE.fullmatch(text.strip())
    return _amount(match[1], point=True) if match else None


def prices_in_prose(text: str) -> Iterator[Decimal]:
    """The prices in a sentence or a title, the likeliest first."""
    return _prices(text, _PROSE_NUMBERS, _rank_in_prose)


def money_in_prose(text: str) -> Iterator[Money]:
    """The prices in a sentence or a title with their currencies, the likeliest first."""
    return _moneys(text, _PROSE_NUMBERS, _rank_in_prose)


def _prices(text: str, numbers: re.Pattern[str], rank: Callable, *, point: bool = False) -> Iterator[Decimal]:
    return (money.amount for money in _moneys(text, numbers, rank, point=point))


def _moneys(
    text: str,
    numbers: re.Pattern[str],
    rank: Callable[[str, str, str], int | None],
    *,
    point: bool = False,
) -> Iterator[Money]:
    point = point or _THREE_DECIMALS.search(text) is not None
    ranked = []
    for match in islice(numbers.finditer(text), MAX_NUMBERS):
        start, end = match.span()
        place = rank(text[max(0, start - NEAR) : start], match.group(), text[end : end + NEAR])
        if place is not None:
            ranked.append((place, start, end))
    for _place, start, end in sorted(ranked):
        amount = _amount(text[start:end], point=point)
        if amount is not None:
            yield Money(amount, _currency_beside(text[max(0, start - NEAR) : start], text[end : end + NEAR]))


def _currency_beside(before: str, after: str) -> str | None:
    """The one currency that the text on the two sides of a number names."""
    signed, named = _SIGN_BEFORE.search(before), _NAME_BEFORE.search(before)
    *letters, sign = signed.groups() if signed else (named and named[1], None)
    sign_after, name_after = (_NAME_AFTER_ITS_OWN if signed or named else _NAME_AFTER).match(after).groups()
    sign = sign or sign_after
    if sign and sign not in _SHARED_SIGNS:
        return _NAMES[sign]
    codes = {_NAMES.get(name.lower(), name) for name in (*letters, name_after) if name}
    if sign:
        codes &= _SHARED_SIGNS[sign]
    return codes.pop() if len(codes) == 1 else None


def _rank(before: str, number: str, after: str) -> int:
    """How likely a number is the price, by the text beside it; 0 is the likeliest."""
    if before.endswith("$"):
        return 0
    if _US_DOLLARS_AFTER.match(after):
        return 1
    if _US_DOLLARS_BEFORE.search(before):
        return 2
    spaces = [match[1] for match in (_CURRENCY_BEFORE.search(before), _CURRENCY_AFTER.match(after)) if match]
    if spaces:
        return 4 if all(spaces) else 3
    return 5


def _rank_in_prose(before: str, number: str, after: str) -> int | None:
    """_rank in a sentence, which holds other numbers too: one without a currency is a price only
    after the word "price" or when it is written like 45.99, not for "1,50 m". A number that may be
    only a part of one, split by a plain space ("1 299,00 kr"), is none: a part is too low a price."""
    starts_a_group = len(number) >= 3 and number[:3].isdecimal() and number[3:4] in ("", ".", ",")
    if starts_a_group and _GROUP_BEFORE.search(before):
        return None
    if number.isdecimal() and len(number) <= 3 and _GROUP_AFTER.match(after):
        return None
    if _FEET_AFTER.match(after) and not _FORINTS.search(number) and not _CURRENCY_BEFORE.search(before):
        return None
    if before.rstrip().endswith("$"):
        return 0
    place = _rank(before, number, after)
    if place != 5 or _PRICE_LABEL_BEFORE.search(before):
        return place
    written_like_one = number[-3:-2] == "." and not (after[:1].isalnum() or after[:1] == "_")
    return 6 if written_like_one else None


def _amount(number: str, *, point: bool) -> Decimal | None:
    """A number with its separators as a Decimal, or None when they are not those of an amount
    (a date, a version, an address) or it has too many digits."""
    separators = [character for character in number if not character.isdecimal()]
    whole, decimals = number, ""
    if separators and separators[-1] in ".," and separators.count(separators[-1]) == 1:
        before, _, after = number.rpartition(separators[-1])
        between_thousands = len(separators) == 1 and len(after) == 3 and len(before) <= 3 and int(before[0]) > 0
        if not between_thousands or (point and separators[-1] == "."):
            whole, decimals = before, after
    if not _is_whole_number(whole):
        return None
    digits = "".join(character for character in whole if character.isdecimal())
    if len(digits) + len(decimals) > MAX_PRICE_DIGITS:
        return None
    return Decimal(f"{digits}.{decimals}" if decimals else digits)


def _is_whole_number(whole: str) -> bool:
    """Whether the separators in `whole`, if any, are of one kind and stand between thousands; with
    "," also as in India ("1,29,999")."""
    marks = {character for character in whole if not character.isdecimal()}
    if not marks:
        return True
    if len(marks) > 1:
        return False
    mark = marks.pop()
    first, *middle, last = whole.split(mark)
    sizes = (2, 3) if mark == "," else (3,)
    return 1 <= len(first) <= 3 and len(last) == 3 and all(len(group) in sizes for group in middle)
