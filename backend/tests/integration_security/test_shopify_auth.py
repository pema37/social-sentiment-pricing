"""
services/integration/shopify_auth.py: which host names are Shopify shops, and how the
HMAC on Shopify's redirects is verified. At the end: the webhook signature checks of the
Shopify and WooCommerce services.

These rules decide where the app's client secret and a merchant's access token may be
sent, and whether an unauthenticated request is believed to come from Shopify (or from
the merchant's WooCommerce store).
"""

import base64
import hashlib
import hmac
import importlib

import pytest

SECRET = "test-client-secret-for-hmac"


@pytest.fixture
def auth():
    return importlib.import_module("services.integration.shopify_auth")


def sign(params: dict[str, str], secret: str = SECRET) -> str:
    """Shopify's signature, written out independently of the code under test."""
    message = "&".join(f"{name}={params[name]}" for name in sorted(params) if name != "hmac")
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


# What Shopify sends to the OAuth callback.
CALLBACK = {
    "code": "0907a61c0c8d55e99db179b68161bc00",
    "host": "YWRtaW4uc2hvcGlmeS5jb20vc3RvcmUvbXktc3RvcmU",
    "shop": "my-store.myshopify.com",
    "state": "nonce-AbC_123-xyz",
    "timestamp": "1337178173",
}

NOT_SHOP_HOSTS = [
    "attacker.example",
    "my-store.myshopify.com.attacker.example",
    "attacker.example/.myshopify.com",
    "attacker.example#.myshopify.com",
    "attacker.example?.myshopify.com",
    "attacker.example\\.myshopify.com",
    "my-store.myshopify.com@attacker.example",
    "user:pw@my-store.myshopify.com",
    "my-store.myshopify.com:8443",
    "my-store.myshopify.com/admin",
    "my-store.myshopify.com?x=1",
    "my-store.myshopify.com#x",
    "my-store.myshopify.com.",
    "my-store.myshopify.comx",
    "my-store.myshopify.co",
    "my-store.notmyshopify.com",
    "my-storexmyshopify.com",  # the dots are dots, not "any character"
    "my-store.myshopifyxcom",
    "a.b.myshopify.com",
    "myshopify.com",
    ".myshopify.com",
    "-store.myshopify.com",
    "my_store.myshopify.com",
    "my store.myshopify.com",
    "my-store.myshopify.com\n",  # "$" in a pattern would let this through
    "\nmy-store.myshopify.com",
    " my-store.myshopify.com",
    "my-store.myshopify.com ",
    "MY-STORE.myshopify.com",  # callers lower-case first
    "my-store.myshopify.c\u03bfm",  # Greek omicron
    "my-store\u3002myshopify.com",  # ideographic full stop, which IDNA maps to "."
    "caf\u00e9.myshopify.com",
    "169.254.169.254",
    "localhost",
    "[::1]",
    "a" * 64 + ".myshopify.com",  # longer than a DNS label
    "",
]


class TestIsShopHost:
    @pytest.mark.parametrize(
        "host",
        [
            "my-store.myshopify.com",
            "a.myshopify.com",
            "0shop.myshopify.com",
            "x-.myshopify.com",
            "a" * 63 + ".myshopify.com",
        ],
    )
    def test_shop_hosts(self, auth, host):
        assert auth.is_shop_host(host) is True

    @pytest.mark.parametrize("host", NOT_SHOP_HOSTS)
    def test_everything_else_is_refused(self, auth, host):
        assert auth.is_shop_host(host) is False

    @pytest.mark.parametrize("value", [None, 5, b"my-store.myshopify.com", ["my-store.myshopify.com"]])
    def test_non_strings_are_refused(self, auth, value):
        assert auth.is_shop_host(value) is False


class TestNormalizeShopDomain:
    @pytest.mark.parametrize(
        "stored",
        [
            "my-store",
            "my-store.myshopify.com",
            "https://my-store.myshopify.com",
            "http://my-store.myshopify.com",
            "https://my-store.myshopify.com/",
            "HTTPS://My-Store.MyShopify.com/",
            "  my-store.myshopify.com  ",
            "My-Store",
        ],
    )
    def test_the_forms_a_shop_is_stored_in_all_give_the_shop_host(self, auth, stored):
        assert auth.normalize_shop_domain(stored) == "my-store.myshopify.com"

    @pytest.mark.parametrize(
        "stored",
        [
            "shop.example.com",  # a custom storefront domain: not where the Admin API lives
            "https://attacker.example",
            "https://attacker.example/",
            "attacker.example:8443",
            "https://my-store.myshopify.com.attacker.example",
            "https://attacker.example/#my-store.myshopify.com",
            "https://attacker.example/?x=.myshopify.com",
            "https://my-store.myshopify.com@attacker.example",
            "https://my-store.myshopify.com:444",
            "https://my-store.myshopify.com/admin",
            "https://https://my-store.myshopify.com",
            "ftp://my-store.myshopify.com",
            "//my-store.myshopify.com",
            "my-store.myshopify.com\n.attacker.example",
            "169.254.169.254",
            "http://127.0.0.1:8000",
            "localhost:8000",
            "my_store",
            "-my-store",
            "",
            "   ",
            "/",
            "https://",
        ],
    )
    def test_anything_that_is_not_a_shop_raises(self, auth, stored):
        with pytest.raises(auth.InvalidShopDomainError) as refused:
            auth.normalize_shop_domain(stored)

        # A ValueError, so existing `except ValueError` paths treat it as an unusable store ...
        assert isinstance(refused.value, ValueError)
        # ... and the text is fixed: the refused value is not echoed.
        assert str(refused.value) == auth.InvalidShopDomainError.MESSAGE
        if stored.strip(" /"):
            assert stored.strip() not in str(refused.value)

    @pytest.mark.parametrize("value", [None, 5, b"my-store"])
    def test_non_strings_raise(self, auth, value):
        with pytest.raises(auth.InvalidShopDomainError):
            auth.normalize_shop_domain(value)


class TestVerifyQueryHmac:
    def test_what_shopify_sends_verifies(self, auth):
        pairs = [*CALLBACK.items(), ("hmac", sign(CALLBACK))]

        assert auth.verify_shopify_query_hmac(pairs, SECRET) is True

    def test_a_mapping_is_accepted_too(self, auth):
        assert auth.verify_shopify_query_hmac({**CALLBACK, "hmac": sign(CALLBACK)}, SECRET) is True

    def test_parameter_order_in_the_url_does_not_matter(self, auth):
        pairs = [("hmac", sign(CALLBACK)), *reversed(list(CALLBACK.items()))]

        assert auth.verify_shopify_query_hmac(pairs, SECRET) is True

    def test_install_request_without_code_or_state_verifies(self, auth):
        install = {"host": CALLBACK["host"], "shop": CALLBACK["shop"], "timestamp": "1337178173"}

        assert auth.verify_shopify_query_hmac({**install, "hmac": sign(install)}, SECRET) is True

    def test_missing_hmac_fails(self, auth):
        assert auth.verify_shopify_query_hmac(CALLBACK, SECRET) is False

    def test_empty_hmac_fails(self, auth):
        assert auth.verify_shopify_query_hmac({**CALLBACK, "hmac": ""}, SECRET) is False

    def test_signature_made_with_another_secret_fails(self, auth):
        assert auth.verify_shopify_query_hmac({**CALLBACK, "hmac": sign(CALLBACK, "another-secret")}, SECRET) is False

    @pytest.mark.parametrize("name", sorted(CALLBACK))
    def test_changing_any_signed_parameter_fails(self, auth, name):
        tampered = {**CALLBACK, name: CALLBACK[name] + "x", "hmac": sign(CALLBACK)}

        assert auth.verify_shopify_query_hmac(tampered, SECRET) is False

    def test_changing_the_shop_fails(self, auth):
        tampered = {**CALLBACK, "shop": "attacker.example", "hmac": sign(CALLBACK)}

        assert auth.verify_shopify_query_hmac(tampered, SECRET) is False

    def test_an_added_parameter_fails(self, auth):
        assert auth.verify_shopify_query_hmac({**CALLBACK, "extra": "1", "hmac": sign(CALLBACK)}, SECRET) is False

    def test_a_removed_parameter_fails(self, auth):
        without_state = {name: value for name, value in CALLBACK.items() if name != "state"}

        assert auth.verify_shopify_query_hmac({**without_state, "hmac": sign(CALLBACK)}, SECRET) is False

    @pytest.mark.parametrize("secret", ["", None])
    def test_missing_secret_fails_closed(self, auth, secret):
        """Even for a signature that is correct for an empty key."""
        signed_with_empty_key = {**CALLBACK, "hmac": sign(CALLBACK, "")}

        assert auth.verify_shopify_query_hmac(signed_with_empty_key, secret) is False

    def test_repeated_parameter_fails_even_if_the_last_value_is_the_signed_one(self, auth):
        """dict() keeps the last value, other readers the first: the checked shop need not be the used one."""
        pairs = [("shop", "attacker.example"), *CALLBACK.items(), ("hmac", sign(CALLBACK))]
        assert dict(pairs) == {**CALLBACK, "hmac": sign(CALLBACK)}  # a dict would hide the first shop

        assert auth.verify_shopify_query_hmac(pairs, SECRET) is False

    def test_repeated_hmac_fails(self, auth):
        pairs = [("hmac", "0" * 64), *CALLBACK.items(), ("hmac", sign(CALLBACK))]

        assert auth.verify_shopify_query_hmac(pairs, SECRET) is False

    @pytest.mark.parametrize("value", ["\u00e9", "\u00e9" * 64, "0" * 63 + "\u0660", "\ud800"])
    def test_non_ascii_hmac_is_a_mismatch_not_an_exception(self, auth, value):
        """hmac.compare_digest() raises TypeError for such a str; that was a 500 on the install route."""
        assert auth.verify_shopify_query_hmac({**CALLBACK, "hmac": value}, SECRET) is False

    def test_upper_case_digest_fails(self, auth):
        assert auth.verify_shopify_query_hmac({**CALLBACK, "hmac": sign(CALLBACK).upper()}, SECRET) is False

    @pytest.mark.parametrize(
        "cut",
        [lambda right: right[:1], lambda right: right[:-1], lambda right: right + "0", lambda right: right[1:]],
        ids=["first-character", "all-but-the-last", "one-more", "all-but-the-first"],
    )
    def test_a_signature_that_only_partly_matches_fails(self, auth, cut):
        """The whole digest has to match: a prefix check would accept a one-character guess 1 time in 16."""
        assert auth.verify_shopify_query_hmac({**CALLBACK, "hmac": cut(sign(CALLBACK))}, SECRET) is False

    def test_non_ascii_parameter_value_is_signed_as_utf8(self, auth):
        params = {**CALLBACK, "locale": "fran\u00e7ais"}

        assert auth.verify_shopify_query_hmac({**params, "hmac": sign(params)}, SECRET) is True

    def test_two_signed_parameters_cannot_be_merged_into_one(self, auth):
        """
        Unescaped, {"shop": "s", "state": "t"} and {"shop": "s&state=t"} produce the same
        text to sign. The delimiters inside a value are escaped, so they do not.
        """
        merged = {name: value for name, value in CALLBACK.items() if name not in ("state", "timestamp")}
        merged["shop"] = f"{CALLBACK['shop']}&state={CALLBACK['state']}&timestamp={CALLBACK['timestamp']}"
        assert sign(merged) == sign(CALLBACK)  # the naive message is identical

        assert auth.verify_shopify_query_hmac({**merged, "hmac": sign(CALLBACK)}, SECRET) is False

    def test_a_name_cannot_carry_a_second_parameter(self, auth):
        real = {"a": "1", "b": "2"}
        forged = {"a=1&b": "2"}
        assert sign(forged) == sign(real)  # the naive message is identical: "a=1&b=2"

        assert auth.verify_shopify_query_hmac({**real, "hmac": sign(real)}, SECRET) is True
        assert auth.verify_shopify_query_hmac({**forged, "hmac": sign(real)}, SECRET) is False

    @pytest.mark.parametrize("params", [[("shop", None), ("hmac", "abc")], [(5, "x"), ("hmac", "abc")]])
    def test_values_that_are_not_text_fail(self, auth, params):
        assert auth.verify_shopify_query_hmac(params, SECRET) is False


class TestSignedTimestamp:
    """
    is_fresh_shopify_timestamp(): how recent the signed `timestamp` of a Shopify redirect must
    be, for the OAuth callback (BUG-361) and the install request (BUG-487), with a fixed clock.
    Moved here from api/v1/routes/integrations/oauth.py (_callback_is_fresh), unchanged.
    """

    NOW = 1_000_000.0

    def test_the_window_is_ten_minutes_back_and_ninety_seconds_ahead(self, auth):
        assert (auth.OAUTH_CALLBACK_MAX_AGE_SECONDS, auth.OAUTH_CALLBACK_MAX_SKEW_SECONDS) == (600, 90)

    @pytest.mark.parametrize(
        ("timestamp", "fresh"),
        [
            ("1000000", True),  # signed this very second
            ("999400", True),  # exactly 10 minutes old
            ("999399", False),  # one second more
            ("1000090", True),  # 90 seconds ahead of our clock
            ("1000091", False),
            ("0999400", True),  # leading zeros are still whole seconds
            ("1700000000", False),  # far ahead
            ("0", False),
        ],
    )
    def test_edges(self, auth, timestamp, fresh):
        assert auth.is_fresh_shopify_timestamp(timestamp, now=self.NOW) is fresh

    @pytest.mark.parametrize(
        "value",
        [
            "",
            "yesterday",
            "1000000.5",
            " 1000000",
            "1000000\n",
            "+1000000",
            "-1",
            "1e6",
            "0xF4240",
            "\u0661\u0660\u0660\u0660\u0660\u0660\u0660",  # 1000000 in Arabic-Indic digits: int() reads it
            "9" * 13,
        ],
    )
    def test_anything_but_whole_seconds_in_ascii_digits_is_refused(self, auth, value):
        assert auth.is_fresh_shopify_timestamp(value, now=self.NOW) is False
        assert auth.shopify_timestamp_offset(value, now=self.NOW) is None

    @pytest.mark.parametrize("value", [None, 1_000_000, 1_000_000.0, b"1000000", ["1000000"]])
    def test_anything_but_text_is_refused(self, auth, value):
        assert auth.is_fresh_shopify_timestamp(value, now=self.NOW) is False
        assert auth.shopify_timestamp_offset(value, now=self.NOW) is None

    @pytest.mark.parametrize(
        ("timestamp", "now", "offset"),
        [("999400", 1_000_000.0, -600), ("1000091", 1_000_000.0, 91), ("1000060", 1_000_000.9, 60)],
    )
    def test_the_offset_logged_for_a_refusal(self, auth, timestamp, now, offset):
        assert auth.shopify_timestamp_offset(timestamp, now=now) == offset


class TestWebhookSignatures:
    """
    POST /api/v1/webhooks/shopify/{id} and /webhooks/woocommerce/{id} check the signature
    header with these methods before reading the body, outside any try block. They
    compared two str with hmac.compare_digest(), which raises TypeError when one of them
    holds a non-ASCII character: a 500 instead of a 401.
    """

    BODY = b'{"id": 42}'
    KEY = "the-webhook-secret"

    @pytest.fixture(params=["shopify", "woocommerce"])
    def service(self, request):
        if request.param == "shopify":
            return importlib.import_module("services.integration.shopify_service").ShopifyService()
        return importlib.import_module("services.integration.woocommerce_service").WooCommerceService()

    def right(self) -> str:
        return base64.b64encode(hmac.new(self.KEY.encode(), self.BODY, hashlib.sha256).digest()).decode()

    def test_the_right_signature_verifies(self, service):
        assert service.verify_webhook_signature(self.BODY, self.right(), self.KEY) is True

    @pytest.mark.parametrize(
        "signature",
        ["é" * 44, "ÿ", "\udcff", "sha256=é", "", "not-the-signature", None],
        ids=["latin-1", "one-byte", "surrogate", "prefixed", "empty", "wrong", "none"],
    )
    def test_a_wrong_or_non_ascii_signature_is_a_mismatch_not_an_exception(self, service, signature):
        assert service.verify_webhook_signature(self.BODY, signature, self.KEY) is False

    def test_a_signature_made_with_another_key_fails(self, service):
        assert service.verify_webhook_signature(self.BODY, self.right(), "another-secret") is False

    def test_shopify_still_accepts_the_sha256_prefix(self):
        service = importlib.import_module("services.integration.shopify_service").ShopifyService()

        assert service.verify_webhook_signature(self.BODY, "sha256=" + self.right(), self.KEY) is True
