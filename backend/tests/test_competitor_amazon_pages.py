"""
BUG-1117: the price of a product on Amazon is the product's own, or none.

Seen on staging, the first time that linked pages were read by themselves (2027-01-01): of seven Amazon pages four
showed a product that Amazon did not sell, or not to the country our server is in. The reader took the first price
of such a page, which was another product's ("1 offer from ..."), from a hidden text without a decimal point: a
camera of 799.00 got a competitor's price of 1.39, and a recommendation to come down to it.

The markup below is that of those pages, with other products.
"""

from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from core import safe_fetch
from services import competitor_scraper as reader

PAGE = "https://www.amazon.com/dp/B000000000"
CAROUSEL = "sims-simsContainer_feature_div_0"
NOT_SHIPPED = (
    "This item cannot be shipped to your selected delivery location. Please choose a different delivery location."
)


def price(whole, cents, *, hidden, symbol="EUR", decimal="", classes="", more=""):
    """An .a-price as Amazon writes it: a hidden text, and the same in parts for the eye."""
    return (
        f'<span class="a-price {classes}" data-a-size="xl" data-a-color="base"{more}>'
        f'<span class="a-offscreen">{hidden}</span><span aria-hidden="true">'
        f'<span class="a-price-symbol">{symbol}</span>'
        f'<span class="a-price-whole">{whole}<span class="a-price-decimal">{decimal}</span></span>'
        f'<span class="a-price-fraction">{cents}</span></span></span>'
    )


OF_ANOTHER_PRODUCT = price("1,390", "34", hidden="EUR1,39034")
TO_PAY = "aok-align-center reinventPricePriceToPayMargin priceToPay apex-pricetopay-value"


def page(own="", stock="In Stock", around=""):
    """A product page: what the product costs (nothing when it is not on sale), and the other products beside it."""
    own = own or f'<div id="outOfStock">{NOT_SHIPPED if stock == "In Stock" else stock}</div>'
    return (
        f'<html><body><div id="dp"><h1 id="title">Camera Mirrorless Z</h1>{around}<div id="apex_desktop">{own}</div>'
        f'<div id="availability"><span>{stock}</span></div></div><div id="{CAROUSEL}"><ol><li>{OF_ANOTHER_PRODUCT}'
        f"</li><li>{price('17', '65', hidden='EUR1765')}</li></ol></div></body></html>"
    )


def shown(*prices, name="corePriceDisplay_desktop_feature_div"):
    return f'<div id="{name}">{"".join(prices)}</div>'


@pytest.fixture
def read(monkeypatch):
    """What a listing at this address gets from a page."""

    async def scrape(html, address=PAGE, config=None):
        async def fetch(*_asked):
            headers = httpx.Headers({"content-type": "text/html; charset=utf-8"})
            return safe_fetch.FetchResult(200, address, headers, html.encode())

        service = reader.CompetitorScraperService()
        monkeypatch.setattr(service, "_fetch_page", fetch)
        listing = SimpleNamespace(
            competitor_product_url=address, current_price=None, currency=None, last_price_update=None
        )
        return await service.scrape_price(listing, SimpleNamespace(scraping_config=config))

    return scrape


@pytest.mark.parametrize("stock", [NOT_SHIPPED, "Currently unavailable."])
async def test_a_product_that_is_not_on_sale_does_not_get_another_ones_price(read, stock):
    result = await read(page(stock=stock))

    assert (result.success, result.price, result.error) == (False, None, reader.NOT_ON_SALE)


async def test_the_products_own_price(read):
    """Its hidden text is empty in the middle of the page, and the words "not available" are about something else."""
    own = shown(price("94", "91", hidden=" ", decimal=".", classes=TO_PAY))
    elsewhere = "<p>Gift wrap is not available for this item. 2 sizes currently unavailable.</p>"

    result = await read(page(own, around=f"<div>{OF_ANOTHER_PRODUCT}</div>{elsewhere}"))

    assert (result.price, result.currency, result.is_available) == (Decimal("94.91"), "EUR", True)


@pytest.mark.parametrize("name", reader._AMAZON_OWN_PRICE)
async def test_each_place_that_holds_the_products_own_price(read, name):
    own = shown(price("94", "91", hidden="EUR94.91", decimal="."), name=name)

    assert (await read(page(own))).price == Decimal("94.91")


@pytest.mark.parametrize(
    ("address", "own", "amount", "currency"),
    [
        (PAGE, price("1,390", "34", hidden="EUR1,39034"), "1390.34", "EUR"),
        (PAGE, price("264", "88", hidden="$264.88", symbol="$", decimal="."), "264.88", "USD"),
        ("https://www.amazon.ca/dp/B0", price("1,264", "00", hidden="$1,264.00", symbol="$", decimal="."), "1264", "CAD"),
        ("https://amazon.com.au/dp/B0", price("64", "00", hidden="$64.00", symbol="$", decimal="."), "64", "AUD"),
        ("https://www.amazon.de/dp/B0", price("1.390", "34", hidden="1.390,34€", symbol="€", decimal=","), "1390.34", "EUR"),
        ("https://www.amazon.co.uk/dp/B0", price("94", "91", hidden="£94.91", symbol="£", decimal="."), "94.91", "GBP"),
        ("https://www.amazon.se/dp/B0", price("1 390", "34", hidden="1 390,34 kr", symbol="kr", decimal=","), "1390.34", "SEK"),
        ("https://www.amazon.co.jp/dp/B0", price("1,390", "", hidden="￥1,390", symbol="￥"), "1390", "JPY"),
        (PAGE, price("1,390", "34", hidden="KES1,390.34", symbol="KES", decimal="."), "1390.34", None),
    ],
)  # fmt: skip
async def test_the_amount_and_whose_currency_it_is(read, address, own, amount, currency):
    result = await read(page(shown(own)), address)

    assert (result.price, result.currency) == (Decimal(amount), currency)


async def test_a_currency_that_the_page_declares_comes_before_the_marketplaces(read):
    offer = '{"@type": "Product", "offers": {"price": "94.91", "priceCurrency": "EUR"}}'

    result = await read(page(around=f'<script type="application/ld+json">{offer}</script>'))

    assert (result.price, result.currency) == (Decimal("94.91"), "EUR")


async def test_a_price_without_its_parts(read):
    """A range of sizes: the lower end, as of several offers anywhere."""
    sizes = [f'<span class="a-price"><span class="a-offscreen">${n}</span></span>' for n in ("12.99", "24.99")]

    result = await read(page(shown(" - ".join(sizes), name="corePrice_desktop")))

    assert (result.price, result.currency) == (Decimal("12.99"), "USD")


@pytest.mark.parametrize("marked", ["apexPriceToPay", ""])
async def test_the_list_price_is_not_the_price(read, marked):
    crossed_out = price("329", "99", hidden="$329.99", symbol="$", decimal=".", more=' data-a-strike="true"')
    by_the_piece = price("2", "65", hidden="$2.65", symbol="$", decimal=".")
    now = price("264", "88", hidden="$264.88", symbol="$", decimal=".", classes=marked)
    in_order = [crossed_out, by_the_piece, now] if marked else [crossed_out, now, by_the_piece]

    assert (await read(page(shown(*in_order)))).price == Decimal("264.88")


async def test_a_robot_check_is_named(read):
    html = (
        "<html><head><title>Amazon.com</title></head><body><h4>Click the button below to continue shopping</h4>"
        '<form method="get" action="/errors/validateCaptcha" name=""><button>Continue shopping</button></form></body>'
    )
    assert (await read(html)).error == reader.ROBOT_CHECK


async def test_a_page_of_amazons_that_says_neither(read):
    assert (await read("<html><body><h1>Sorry! Something went wrong</h1></body></html>")).error == reader.NO_PRICE


async def test_a_selector_of_the_merchants_own_comes_first(read):
    result = await read(page(around='<b class="mine">EUR 81.50</b>'), config={"price_selector": ".mine"})

    assert (result.price, result.currency) == (Decimal("81.50"), "EUR")


@pytest.mark.parametrize(
    "address",
    [
        "https://notamazon.com/p",
        "https://amazon.com.shop.example/p",
        "https://shop.example/amazon.com",
        "https://com/p",
    ],
)
async def test_other_shops_are_read_as_before(read, address):
    """Whoever builds pages with Amazon's markup: the first price on the page."""
    own = price("17", "65", hidden="EUR17.65", decimal=".")

    result = await read(f"<html><body><div>{own}</div></body></html>", address)

    assert (result.price, result.currency) == (Decimal("17.65"), "EUR")
