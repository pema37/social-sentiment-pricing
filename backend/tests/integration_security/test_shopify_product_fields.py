"""
The product fields ShopifyProductsMixin asks for: none deprecated (BUG-468).

The ProductFields fragment of fetch_products and fetch_single_product asked for
Product.bodyHtml and Product.images. Both are deprecated in 2026-01, the oldest Admin API
version Shopify still serves, which answers this app's requests for 2025-10 (no longer
supported since 2026-10-16); Shopify's reasons, already in 2025-10: bodyHtml "Use
`descriptionHtml` instead.", images "Use `media` instead.". The fragment now asks for
descriptionHtml and for the product's media, images only (media_type:IMAGE), in the order
images had (both sort by POSITION by default), and _parse_graphql_product reads them into the
same ExternalProduct fields: description (the HTML) and images (the URLs, in order). A
MediaImage has no image until it is ready (MediaImage.image is null until status is READY):
such media, and media that are not images, give no URL.

The real service (conftest.py imports the application from disk). The parsing tests call
_parse_graphql_product; TestOnTheWire sends the queries through the real _graphql to the
`network` fixture.
"""

import importlib
import json

import httpx
import pytest

SHOP = "my-store.myshopify.com"
GRAPHQL_URL = f"https://{SHOP}/admin/api/2025-10/graphql.json"
TOKEN = "shpat_the_merchants_access_token"

MEDIA_SELECTION = (
    'media(first: 10, query: "media_type:IMAGE") { edges { node { ... on MediaImage { image { url } } } } }'
)


def squeezed(text: str) -> str:
    return " ".join(text.split())


def image(url: str | None) -> dict:
    """A MediaImage node as the fragment selects it; url None: an image that is not ready yet."""
    return {"image": {"url": url} if url is not None else None}


def product_node(product_id: int = 42, description: str = "<p>Nice <strong>widget</strong></p>", media=None) -> dict:
    """A product node in the shape of the ProductFields fragment."""
    if media is None:
        media = [image("https://cdn.example/a.jpg"), image("https://cdn.example/b.jpg")]
    return {
        "id": f"gid://shopify/Product/{product_id}",
        "title": "Widget",
        "descriptionHtml": description,
        "vendor": "TestCo",
        "productType": "Gadget",
        "tags": ["a", "b"],
        "status": "ACTIVE",
        "createdAt": "2026-01-15T10:30:00Z",
        "updatedAt": "2026-01-16T10:30:00Z",
        "media": {"edges": [{"node": node} for node in media]},
        "variants": {
            "edges": [
                {
                    "node": {
                        "id": f"gid://shopify/ProductVariant/{product_id}0",
                        "title": "Default",
                        "price": "19.99",
                        "sku": f"SKU-{product_id}",
                        "compareAtPrice": None,
                        "inventoryQuantity": 5,
                    }
                }
            ]
        },
    }


@pytest.fixture
def products():
    return importlib.import_module("services.integration.shopify_products")


@pytest.fixture
def svc(network):
    return importlib.import_module("services.integration.shopify_service").ShopifyService()


# ---------------------------------------------------------------------------
# What the fragment asks for
# ---------------------------------------------------------------------------


class TestTheFragment:
    def test_it_asks_for_no_deprecated_product_field(self, products):
        fragment = squeezed(products.ShopifyProductsMixin._PRODUCT_FIELDS)

        assert "bodyHtml" not in fragment
        assert "images(" not in fragment

    def test_it_asks_for_the_description_and_the_images_among_the_media(self, products):
        fragment = squeezed(products.ShopifyProductsMixin._PRODUCT_FIELDS)

        assert fragment.startswith("fragment ProductFields on Product { id title descriptionHtml vendor ")
        assert MEDIA_SELECTION in fragment

    def test_the_rest_is_unchanged(self, products):
        fragment = squeezed(products.ShopifyProductsMixin._PRODUCT_FIELDS)

        assert "vendor productType tags status createdAt updatedAt" in fragment
        # pageInfo since BUG-656: it says whether the product has more variants than came with it
        assert (
            "variants(first: 250) { edges { node { id title price sku compareAtPrice inventoryQuantity } } "
            "pageInfo { hasNextPage } }" in fragment
        )

    def test_the_query_for_one_product_asks_for_the_same_and_all_variants(self, products):
        """Shopify: "first cannot exceed 2048" for one product, "... 250" for the products of a list (BUG-656)."""
        mixin = products.ShopifyProductsMixin
        fragment = squeezed(mixin._PRODUCT_FIELDS)

        assert squeezed(mixin._SINGLE_PRODUCT_QUERY) == (
            fragment.replace("variants(first: 250)", "variants(first: 2048)")
            + " query FetchProduct($id: ID!) { product(id: $id) { ...ProductFields } }"
        )

    def test_its_braces_balance(self, products):
        fragment = products.ShopifyProductsMixin._PRODUCT_FIELDS
        depth = 0
        for character in fragment:
            depth += {"{": 1, "}": -1}.get(character, 0)
            assert depth >= 0
        assert depth == 0


# ---------------------------------------------------------------------------
# What _parse_graphql_product makes of it: the same ExternalProduct as before
# ---------------------------------------------------------------------------


class TestParsing:
    def test_the_description_and_the_image_urls_in_order(self, svc):
        product = svc._parse_graphql_product(product_node())

        assert product.description == "<p>Nice <strong>widget</strong></p>"
        assert product.images == ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"]

    def test_every_other_field_as_before(self, svc):
        product = svc._parse_graphql_product(product_node())

        assert (product.id, product.title, product.vendor, product.product_type, product.tags) == (
            "42",
            "Widget",
            "TestCo",
            "Gadget",
            ["a", "b"],
        )
        assert (product.price, product.sku, product.inventory_quantity, product.compare_at_price) == (
            19.99,
            "SKU-42",
            5,
            None,
        )
        assert [variant.id for variant in product.variants] == ["420"]
        assert (product.created_at.isoformat(), product.updated_at.isoformat()) == (
            "2026-01-15T10:30:00+00:00",
            "2026-01-16T10:30:00+00:00",
        )

    def test_an_empty_description(self, svc):
        assert svc._parse_graphql_product(product_node(description="")).description == ""

    @pytest.mark.parametrize(
        "media",
        [
            pytest.param([image("https://cdn.example/a.jpg"), image(None)], id="image-not-ready"),
            pytest.param([image("https://cdn.example/a.jpg"), {}], id="media-that-is-not-an-image"),
            pytest.param([image("https://cdn.example/a.jpg"), {"image": {}}], id="image-without-url"),
            pytest.param([image("https://cdn.example/a.jpg"), {"image": {"url": ""}}], id="empty-url"),
            pytest.param([image("https://cdn.example/a.jpg"), None], id="null-node"),
        ],
    )
    def test_media_without_an_image_url_give_none(self, svc, media):
        assert svc._parse_graphql_product(product_node(media=media)).images == ["https://cdn.example/a.jpg"]

    @pytest.mark.parametrize(
        "change",
        [
            pytest.param(lambda node: node.pop("media"), id="media-missing"),
            pytest.param(lambda node: node.update(media=None), id="media-null"),
            pytest.param(lambda node: node.update(media={"edges": None}), id="edges-null"),
            pytest.param(lambda node: node.update(media={"edges": []}), id="no-media"),
        ],
    )
    def test_no_media_no_images(self, svc, change):
        node = product_node()
        change(node)

        assert svc._parse_graphql_product(node).images == []

    def test_the_deprecated_fields_are_no_longer_read(self, svc):
        """An answer still carrying them (it cannot, the query no longer asks) gives nothing from them."""
        node = product_node(media=[])
        del node["descriptionHtml"]
        node["bodyHtml"] = "<p>old</p>"
        node["images"] = {"edges": [{"node": {"url": "https://cdn.example/old.jpg"}}]}

        product = svc._parse_graphql_product(node)

        assert (product.description, product.images) == ("", [])


# ---------------------------------------------------------------------------
# On the wire: the queries the shop receives, and what comes back from its answers
# ---------------------------------------------------------------------------


def query_of(request: httpx.Request) -> str:
    return squeezed(json.loads(request.content)["query"])


class TestOnTheWire:
    async def test_fetch_products(self, svc, network):
        second = product_node(7, description="<p>Second</p>", media=[image("https://cdn.example/c.jpg")])
        data = {
            "products": {
                "edges": [{"node": product_node(), "cursor": "c42"}, {"node": second, "cursor": "c7"}],
                "pageInfo": {"hasNextPage": True},
            }
        }
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": data}))

        result = await svc.fetch_products(SHOP, TOKEN)

        assert result.success is True
        assert [(p.id, p.description, p.images) for p in result.products] == [
            ("42", "<p>Nice <strong>widget</strong></p>", ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"]),
            ("7", "<p>Second</p>", ["https://cdn.example/c.jpg"]),
        ]
        [request] = network.requests
        assert "...ProductFields" in query_of(request) and MEDIA_SELECTION in query_of(request)
        assert "bodyHtml" not in query_of(request) and "images(" not in query_of(request)

    async def test_fetch_single_product(self, svc, network):
        network.answer("POST", GRAPHQL_URL, httpx.Response(200, json={"data": {"product": product_node()}}))

        product = await svc.fetch_single_product(SHOP, TOKEN, "42")

        assert (product.id, product.description, product.images) == (
            "42",
            "<p>Nice <strong>widget</strong></p>",
            ["https://cdn.example/a.jpg", "https://cdn.example/b.jpg"],
        )
        [request] = network.requests
        assert json.loads(request.content)["variables"] == {"id": "gid://shopify/Product/42"}
        assert "descriptionHtml" in query_of(request) and MEDIA_SELECTION in query_of(request)
        assert "bodyHtml" not in query_of(request) and "images(" not in query_of(request)
