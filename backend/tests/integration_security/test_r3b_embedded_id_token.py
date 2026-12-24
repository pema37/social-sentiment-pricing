"""
Shopify ID tokens are verified before anything is done for the shop they name (review F1).

Inside the Shopify admin the app runs in an iframe and proves who is using it with the ID
token App Bridge hands it (formerly "session token"): a JWT signed with HS256 and the app's
client secret. Until 2026-12-15 no backend module verified one, so every request of the
embedded app answered 401.

services/integration/shopify_session_token.py is the verifier: pure, no database, no network.
What Shopify documents (https://shopify.dev/docs/apps/build/authentication-authorization/id-tokens,
read 2026-12-15), and what is checked here with tokens made in this file:

  * signed with HS256 and the client secret, and no other algorithm ("none" included);
  * exp in the future and nbf in the past, both required, 10 seconds of leeway for clocks;
  * aud is the app's client ID, and nothing besides it;
  * dest is the shop's https origin, a <name>.myshopify.com host and nothing around it;
  * iss is dest + "/admin".

The tokens are signed here with hmac and hashlib, not with the library the verifier uses.
"""

import base64
import dataclasses
import hashlib
import hmac
import importlib
import json
import logging
import time
from datetime import datetime

import pytest

CLIENT_ID = "test-client-id"  # conftest.CLIENT_ID
CLIENT_SECRET = "test-client-secret-for-hmac"  # conftest.CLIENT_SECRET
SHOP = "cool-store.myshopify.com"

# The clock the verifier is given in most tests: 2026-12-15, in whole seconds.
NOW = 1_797_300_000
LEEWAY = 10
ABSENT = object()

DIGESTS = {"HS256": hashlib.sha256, "HS384": hashlib.sha384, "HS512": hashlib.sha512}


# ---------------------------------------------------------------------------
# Tokens, as Shopify makes them
# ---------------------------------------------------------------------------


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign(signing_input: str, secret: str = CLIENT_SECRET, digest=hashlib.sha256) -> str:
    return b64(hmac.new(secret.encode(), signing_input.encode(), digest).digest())


def claims(**changes) -> dict:
    """The claims of an ID token for SHOP issued at NOW; a claim given as ABSENT is left out."""
    document = {
        "iss": f"https://{SHOP}/admin",
        "dest": f"https://{SHOP}",
        "aud": CLIENT_ID,
        "sub": "7341029",
        "exp": NOW + 60,
        "nbf": NOW,
        "iat": NOW,
        "jti": "f8912129-1af6-4cad-9ca3-76b0f7621087",
        "sid": "aaea182f2732d44c23057c0fea584021a4485b2bd25d3eb7fd349313ad24c685",
    }
    document.update(changes)
    return {name: value for name, value in document.items() if value is not ABSENT}


def at(dest: str, **changes) -> dict:
    """Claims whose dest is `dest`, with the iss that belongs to it: only dest is at fault."""
    return claims(dest=dest, iss=f"{dest}/admin", **changes)


def id_token(payload=None, *, secret: str = CLIENT_SECRET, alg="HS256", signed_as: str | None = None) -> str:
    """
    A compact JWS of `payload` (default: claims()), its header naming `alg`, signed with the
    HMAC of `signed_as` (default: the header's algorithm, SHA-256 for one that is no HMAC).
    """
    header = {"alg": alg, "typ": "JWT"}
    document = claims() if payload is None else payload
    signing_input = f"{b64(json.dumps(header).encode())}.{b64(json.dumps(document).encode())}"
    digest = DIGESTS.get(signed_as or (alg if isinstance(alg, str) else ""), hashlib.sha256)
    return f"{signing_input}.{sign(signing_input, secret, digest)}"


def raw_token(header: bytes, payload: bytes) -> str:
    """A correctly signed compact JWS of exactly these header and payload bytes."""
    signing_input = f"{b64(header)}.{b64(payload)}"
    return f"{signing_input}.{sign(signing_input)}"


def token_of_length(length: int) -> str:
    """A valid ID token of exactly `length` characters (a claim the verifier ignores pads it)."""
    for padding in range(length):
        token = id_token(claims(pad="x" * padding))
        if len(token) == length:
            return token
        if len(token) > length + 4:
            break
    raise AssertionError(f"no token of {length} characters")


# ---------------------------------------------------------------------------
# The verifier
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def verifier(real_application_modules):
    return importlib.import_module("services.integration.shopify_session_token")


@pytest.fixture
def verify(verifier):
    """verify(token) -> the identity, with the clock at NOW."""
    return lambda token, now=NOW: verifier.verify_shopify_id_token(token, now=now)


@pytest.fixture
def refused(verifier):
    """refused(token) -> the reason word the verifier refuses the token with (the clock at NOW)."""

    def reason(token, now=NOW) -> str:
        with pytest.raises(verifier.ShopifyIdTokenError) as refusal:
            verifier.verify_shopify_id_token(token, now=now)
        error = refusal.value
        assert error.reason in verifier.REASONS
        # A fixed word and nothing of the token: the text of the error is what a log would get.
        assert str(error) == error.reason
        # No library error rides along (its text may quote the token).
        assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)
        return error.reason

    return reason


# ---------------------------------------------------------------------------
# Tokens that are accepted
# ---------------------------------------------------------------------------


class TestAGoodToken:
    def test_names_the_shop_the_user_and_the_session(self, verifier, verify):
        identity = verify(id_token())

        assert identity == verifier.ShopifyIdentity(
            shop=SHOP,
            shopify_user="7341029",
            session_id="aaea182f2732d44c23057c0fea584021a4485b2bd25d3eb7fd349313ad24c685",
            expires_at=NOW + 60,
        )

    def test_only_the_shop_is_shown_when_the_identity_is_printed(self, verify):
        """So that a log line made from the identity holds no claim but the shop host."""
        identity = verify(id_token())

        for text in (repr(identity), str(identity), f"{identity}"):
            assert SHOP in text
            for claim in ("7341029", "aaea182f2732d44c", str(NOW + 60)):
                assert claim not in text

    def test_the_identity_cannot_be_changed(self, verify):
        identity = verify(id_token())

        with pytest.raises(dataclasses.FrozenInstanceError):
            identity.shop = "another-store.myshopify.com"

    def test_the_default_clock_is_the_systems(self, verifier):
        """Without `now` the token is judged at the time of the call."""
        current = int(time.time())
        fresh = id_token(claims(exp=current + 60, nbf=current - 5, iat=current - 5))
        stale = id_token(claims(exp=current - 3600, nbf=current - 3660, iat=current - 3660))

        assert verifier.verify_shopify_id_token(fresh).shop == SHOP
        with pytest.raises(verifier.ShopifyIdTokenError) as refusal:
            verifier.verify_shopify_id_token(stale)
        assert refusal.value.reason == "expired"

    def test_aud_as_a_list_of_exactly_the_client_id(self, verify):
        assert verify(id_token(claims(aud=[CLIENT_ID]))).shop == SHOP

    @pytest.mark.parametrize(
        ("sub", "user"),
        [("7341029", "7341029"), (7341029, "7341029"), (ABSENT, None), (None, None), ("", None), (True, None)],
        ids=["text", "number", "absent", "null", "empty", "boolean"],
    )
    def test_the_shopify_user_is_text_or_nothing(self, verify, sub, user):
        assert verify(id_token(claims(sub=sub))).shopify_user == user

    @pytest.mark.parametrize(
        ("sid", "session"),
        [("abc123", "abc123"), (ABSENT, None), (None, None), ("", None), (17, None)],
        ids=["text", "absent", "null", "empty", "number"],
    )
    def test_the_session_id_is_text_or_nothing(self, verify, sid, session):
        assert verify(id_token(claims(sid=sid))).session_id == session

    def test_claims_it_does_not_know_are_ignored(self, verify):
        assert verify(id_token(claims(iat=ABSENT, jti=ABSENT, sig="x", extra={"a": [1, 2]}))).shop == SHOP

    def test_exp_with_a_fraction(self, verify):
        """A NumericDate may have one (RFC 7519); expires_at is whole seconds."""
        assert verify(id_token(claims(exp=NOW + 60.75))).expires_at == NOW + 60

    @pytest.mark.parametrize("name", ["a", "a1", "0-9", "x" * 63, "my-store-2"])
    def test_every_shop_host_shopify_can_issue_for(self, verify, name):
        host = f"{name}.myshopify.com"

        assert verify(id_token(at(f"https://{host}"))).shop == host

    def test_the_longest_token_accepted(self, verifier, verify):
        assert verifier.MAX_TOKEN_LENGTH == 4096
        assert verify(token_of_length(4096)).shop == SHOP


# ---------------------------------------------------------------------------
# The signature and the algorithm
# ---------------------------------------------------------------------------


class TestTheSignature:
    def test_another_secret(self, refused):
        assert refused(id_token(secret="another-apps-client-secret")) == "signature"

    def test_the_client_id_is_not_the_key(self, refused):
        """The client ID is public: it is in every authorize URL."""
        assert refused(id_token(secret=CLIENT_ID)) == "signature"

    def test_a_changed_claim(self, refused):
        """The claims of a good token with another shop, under the signature of the good token."""
        head, _payload, signature = id_token().split(".")
        forged = b64(json.dumps(at("https://victim-store.myshopify.com")).encode())

        assert refused(f"{head}.{forged}.{signature}") == "signature"

    def test_a_signature_cut_short(self, refused):
        head, payload, signature = id_token().split(".")

        assert refused(f"{head}.{payload}.{signature[:20]}") == "signature"

    def test_signed_with_another_digest_under_an_hs256_header(self, refused):
        assert refused(id_token(alg="HS256", signed_as="HS384")) == "signature"

    @pytest.mark.parametrize("alg", ["none", "None", "NONE", "nOnE"])
    def test_alg_none_without_a_signature(self, refused, alg):
        """What an unsigned JWT looks like: header.payload. and nothing after the last dot."""
        unsigned = id_token(alg=alg).rsplit(".", 1)[0] + "."

        assert refused(unsigned) == "malformed"

    @pytest.mark.parametrize("alg", ["none", "None", "NONE", "nOnE"])
    def test_alg_none_with_a_signature(self, refused, alg):
        assert refused(id_token(alg=alg)) == "algorithm"

    @pytest.mark.parametrize("alg", ["HS384", "HS512"])
    def test_another_hmac_algorithm_correctly_signed_with_the_secret(self, refused, alg):
        assert refused(id_token(alg=alg)) == "algorithm"

    @pytest.mark.parametrize(
        "alg",
        ["RS256", "ES256", "PS256", "EdDSA", "hs256", "HS256 ", "", None, 256, ["HS256"], {"alg": "HS256"}, ABSENT],
        ids=[
            "RS256",
            "ES256",
            "PS256",
            "EdDSA",
            "lower-case",
            "space",
            "empty",
            "null",
            "number",
            "list",
            "object",
            "absent",
        ],
    )
    def test_any_other_alg_value(self, refused, alg):
        """Signed with HS256 and the secret all the same: the header alone refuses it."""
        header = {"typ": "JWT"} if alg is ABSENT else {"alg": alg, "typ": "JWT"}

        assert refused(raw_token(json.dumps(header).encode(), json.dumps(claims()).encode())) == "algorithm"


# ---------------------------------------------------------------------------
# exp and nbf
# ---------------------------------------------------------------------------


class TestTheTimes:
    def test_expired(self, refused):
        assert refused(id_token(claims(exp=NOW - 60, nbf=NOW - 120))) == "expired"

    def test_not_yet_valid(self, refused):
        assert refused(id_token(claims(nbf=NOW + 60, exp=NOW + 120))) == "not_yet_valid"

    @pytest.mark.parametrize(
        ("exp", "accepted"),
        [(NOW + 1, True), (NOW, True), (NOW - LEEWAY + 1, True), (NOW - LEEWAY, False), (NOW - LEEWAY - 1, False)],
    )
    def test_the_leeway_of_exp(self, verify, refused, exp, accepted):
        """Accepted until 10 seconds after exp, and not at that second (RFC 7519: "on or after")."""
        token = id_token(claims(exp=exp, nbf=NOW - 60))

        if accepted:
            assert verify(token).expires_at == exp
        else:
            assert refused(token) == "expired"

    @pytest.mark.parametrize(
        ("nbf", "accepted"),
        [(NOW - 1, True), (NOW, True), (NOW + LEEWAY, True), (NOW + LEEWAY + 1, False)],
    )
    def test_the_leeway_of_nbf(self, verify, refused, nbf, accepted):
        """Accepted from 10 seconds before nbf."""
        token = id_token(claims(nbf=nbf, exp=NOW + 120))

        if accepted:
            assert verify(token).shop == SHOP
        else:
            assert refused(token) == "not_yet_valid"

    def test_the_leeway_is_ten_seconds(self, verifier):
        assert verifier.CLOCK_LEEWAY_SECONDS == LEEWAY

    def test_a_clock_between_two_seconds(self, verify, refused):
        token = id_token(claims(exp=NOW - LEEWAY + 1, nbf=NOW - 60))

        assert verify(token, now=NOW + 0.999).shop == SHOP
        assert refused(token, now=NOW + 1.0) == "expired"

    def test_exp_missing(self, refused):
        """The library accepts a token without exp unless told to require it: it never expires."""
        assert refused(id_token(claims(exp=ABSENT))) == "no_expiry"

    def test_nbf_missing(self, refused):
        assert refused(id_token(claims(nbf=ABSENT))) == "no_not_before"

    @pytest.mark.parametrize(
        "value",
        [None, str(NOW + 60), True, [NOW + 60], {"t": NOW + 60}, ""],
        ids=["null", "text", "boolean", "list", "object", "empty"],
    )
    def test_exp_that_is_not_a_number(self, refused, value):
        """Text digits included: the library reads them with int(), and raises TypeError for null."""
        assert refused(id_token(claims(exp=value))) == "no_expiry"

    @pytest.mark.parametrize(
        "value",
        [None, str(NOW), False, [NOW], {"t": NOW}, ""],
        ids=["null", "text", "boolean", "list", "object", "empty"],
    )
    def test_nbf_that_is_not_a_number(self, refused, value):
        assert refused(id_token(claims(nbf=value))) == "no_not_before"

    @pytest.mark.parametrize("literal", ["Infinity", "-Infinity", "NaN", "1e999"])
    def test_exp_that_is_no_time(self, refused, literal):
        """Python's JSON reader takes these; 1e999 is read as infinity."""
        payload = json.dumps(claims(exp=0)).replace('"exp": 0', f'"exp": {literal}')
        assert f'"exp": {literal}' in payload

        assert refused(raw_token(b'{"alg":"HS256","typ":"JWT"}', payload.encode())) == "no_expiry"

    @pytest.mark.parametrize("literal", ["Infinity", "-Infinity", "NaN", "-1e999"])
    def test_nbf_that_is_no_time(self, refused, literal):
        payload = json.dumps(claims(nbf=0)).replace('"nbf": 0', f'"nbf": {literal}')
        assert f'"nbf": {literal}' in payload

        assert refused(raw_token(b'{"alg":"HS256","typ":"JWT"}', payload.encode())) == "no_not_before"


# ---------------------------------------------------------------------------
# aud, dest and iss
# ---------------------------------------------------------------------------


class TestTheAudience:
    @pytest.mark.parametrize(
        "aud",
        [
            "another-apps-client-id",
            CLIENT_ID.upper(),
            f"{CLIENT_ID} ",
            "",
            ABSENT,
            None,
            [],
            ["another-apps-client-id"],
            [CLIENT_ID, "another-apps-client-id"],
            ["another-apps-client-id", CLIENT_ID],
            [CLIENT_ID, CLIENT_ID],
            [[CLIENT_ID]],
            {"aud": CLIENT_ID},
            17,
            True,
        ],
        ids=[
            "another-app",
            "other-case",
            "trailing-space",
            "empty",
            "absent",
            "null",
            "empty-list",
            "list-of-another",
            "list-with-another-after",
            "list-with-another-before",
            "list-of-two",
            "nested-list",
            "object",
            "number",
            "boolean",
        ],
    )
    def test_anything_but_the_client_id(self, refused, aud):
        """
        A token Shopify signed for another app of the same partner is not for this one. The
        library accepts a token without aud, and a list that holds the client ID among others.
        """
        assert refused(id_token(claims(aud=aud))) == "audience"


class TestTheDestination:
    @pytest.mark.parametrize(
        "dest",
        [
            f"https://{SHOP}/",
            f"https://{SHOP}/admin",
            f"https://{SHOP}:443",
            f"https://{SHOP}:8443",
            f"https://user@{SHOP}",
            f"https://user:secret@{SHOP}",
            f"https://{SHOP}?shop=x",
            f"https://{SHOP}#x",
            f"https://{SHOP.upper()}",
            "https://Cool-Store.myshopify.com",
            f"HTTPS://{SHOP}",
            f"http://{SHOP}",
            f"//{SHOP}",
            SHOP,
            f" https://{SHOP}",
            f"https://{SHOP} ",
            f"https://{SHOP}\n",
            f"https://{SHOP}.",
            "https://cool-store.example.com",
            "https://myshopify.com",
            "https://.myshopify.com",
            "https://-store.myshopify.com",
            "https://cool_store.myshopify.com",
            "https://a.b.myshopify.com",
            f"https://{SHOP}.evil.example",
            "https://evil.example/cool-store.myshopify.com",
            "https://cool-store.myshopify.com.evil.example",
            "https://admin.shopify.com/store/cool-store",
            "https://" + "x" * 64 + ".myshopify.com",
            "https://cool-störe.myshopify.com",
            "https://",
            "",
        ],
    )
    def test_anything_but_the_https_origin_of_a_shop(self, refused, dest):
        assert refused(id_token(at(dest))) == "destination"

    @pytest.mark.parametrize("dest", [ABSENT, None, 17, True, [f"https://{SHOP}"], {"dest": f"https://{SHOP}"}])
    def test_a_dest_that_is_not_text(self, refused, dest):
        assert refused(id_token(claims(dest=dest))) == "destination"

    def test_the_rule_for_a_shop_host_is_the_shared_one(self, verifier):
        """Imported, not copied: one rule for where the client secret and a token may be sent."""
        shopify_auth = importlib.import_module("services.integration.shopify_auth")

        assert verifier.is_shop_host is shopify_auth.is_shop_host


class TestTheIssuer:
    @pytest.mark.parametrize(
        "iss",
        [
            "https://another-store.myshopify.com/admin",
            f"https://{SHOP}",
            f"https://{SHOP}/",
            f"https://{SHOP}/admin/",
            f"https://{SHOP}/ADMIN",
            f"https://{SHOP}/admin?x=1",
            f"https://{SHOP}/administrator",
            f"http://{SHOP}/admin",
            f"https://{SHOP.upper()}/admin",
            "https://admin.shopify.com/store/cool-store",
            "",
            ABSENT,
            None,
            17,
            [f"https://{SHOP}/admin"],
        ],
    )
    def test_anything_but_dest_and_admin(self, refused, iss):
        """A token whose issuer is one shop and whose destination is another names neither."""
        assert refused(id_token(claims(iss=iss))) == "issuer"


# ---------------------------------------------------------------------------
# Texts that are no ID token
# ---------------------------------------------------------------------------


class TestWhatIsNotAToken:
    def test_longer_than_the_limit(self, refused):
        """Refused by its length alone, before anything is decoded: this one is valid otherwise."""
        assert refused(token_of_length(4097)) == "oversized"

    def test_far_longer_than_the_limit(self, refused):
        assert refused("a" * 1_000_000) == "oversized"
        assert refused(f"{'a' * 5000}.{'b' * 5000}.{'c' * 5000}") == "oversized"

    @pytest.mark.parametrize(
        "text",
        [
            "",
            " ",
            "not-a-jwt",
            "a.b",
            "a.b.c.d",
            "..",
            "a..c",
            ".b.c",
            "a.b.",
            "é.é.é",
            "\ud800.\ud800.\ud800",
            "eyJhbGciOiJIUzI1NiJ9.e30.c2ln\n",
            "Bearer eyJhbGciOiJIUzI1NiJ9.e30.c2ln",
            "eyJhbGciOiJIUzI1NiJ9.e30.c2ln=",
            "eyJhbGciOiJIUzI1NiJ9.e30.c2+n",
            "eyJhbGciOiJIUzI1NiJ9.e30.c2/n",
            "eyJhbGciOiJIUzI1NiJ9 .e30.c2ln",
        ],
    )
    def test_a_text_that_is_not_three_base64url_parts(self, refused, text):
        assert refused(text) == "malformed"

    @pytest.mark.parametrize("value", [None, 17, b"a.b.c", ["a.b.c"], {"token": "a.b.c"}])
    def test_a_value_that_is_not_text(self, refused, value):
        assert refused(value) == "malformed"

    @pytest.mark.parametrize("extra", ["=", "==", " ", "\n", ".", ".x", "\x00"])
    def test_a_good_token_with_something_after_it(self, refused, extra):
        """The library decodes base64 leniently and would verify some of these as the token itself."""
        assert refused(id_token() + extra) == "malformed"

    @pytest.mark.parametrize(
        "header",
        [b"not json", b"[]", b'"HS256"', b"17", b"null", b"\xff\xfe", b"{", b"[" * 2000],
        ids=["text", "list", "string", "number", "null", "not-utf-8", "cut-short", "deeply-nested"],
    )
    def test_a_header_that_is_no_json_object(self, refused, header):
        assert refused(raw_token(header, json.dumps(claims()).encode())) == "malformed"

    @pytest.mark.parametrize(
        "payload",
        [b"not json", b"[]", b'"text"', b"17", b"null", b"\xff\xfe", b"{", b"[" * 2000],
        ids=["text", "list", "string", "number", "null", "not-utf-8", "cut-short", "deeply-nested"],
    )
    def test_a_correctly_signed_payload_that_is_no_json_object(self, refused, payload):
        assert refused(raw_token(b'{"alg":"HS256","typ":"JWT"}', payload)) == "malformed"

    def test_an_empty_object(self, refused):
        """Correctly signed, no claim at all: the first claim asked for is missing."""
        assert refused(raw_token(b'{"alg":"HS256","typ":"JWT"}', b"{}")) in {"no_expiry", "no_not_before"}


# ---------------------------------------------------------------------------
# The app's own configuration
# ---------------------------------------------------------------------------


class TestWithoutTheClientIdOrSecret:
    @pytest.mark.parametrize(
        ("client_id", "client_secret"),
        [
            (None, CLIENT_SECRET),
            ("", CLIENT_SECRET),
            ("   ", CLIENT_SECRET),
            (CLIENT_ID, None),
            (CLIENT_ID, ""),
            (CLIENT_ID, "   "),
            (None, None),
        ],
    )
    def test_nothing_can_be_verified(self, verifier, settings, monkeypatch, client_id, client_secret):
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_ID", client_id)
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", client_secret)

        for token in (id_token(), id_token(secret=""), "not-a-jwt", "a" * 5000):
            with pytest.raises(verifier.ShopifyIdTokenNotConfigured) as refusal:
                verifier.verify_shopify_id_token(token, now=NOW)
            assert refusal.value.reason == "not_configured"
            assert str(refusal.value) == "not_configured"

    @pytest.mark.parametrize(
        "secret",
        [
            "-----BEGIN PUBLIC KEY-----\nMFkwEwYHKoZIzj0CAQY=\n-----END PUBLIC KEY-----",
            "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----",
            "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQC7 someone@example",
        ],
        ids=["pem-public-key", "pem-certificate", "ssh-key"],
    )
    def test_a_secret_the_library_refuses_as_a_key(self, verifier, settings, monkeypatch, secret):
        """python-jose takes nothing that looks like a PEM or SSH key for an HMAC secret: not a bad token's fault."""
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", secret)

        for token in (id_token(), id_token(secret=secret), "not-a-jwt"):
            with pytest.raises(verifier.ShopifyIdTokenNotConfigured) as refusal:
                verifier.verify_shopify_id_token(token, now=NOW)
            assert refusal.value.__cause__ is None and refusal.value.__suppress_context__

    def test_it_is_an_id_token_error(self, verifier):
        """So that code which only knows ShopifyIdTokenError still refuses."""
        assert issubclass(verifier.ShopifyIdTokenNotConfigured, verifier.ShopifyIdTokenError)

    def test_a_token_signed_with_an_empty_key_is_not_accepted_when_the_secret_is_missing(
        self, verifier, settings, monkeypatch
    ):
        """HMAC with an empty key is computable by anyone."""
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", "")

        with pytest.raises(verifier.ShopifyIdTokenError):
            verifier.verify_shopify_id_token(id_token(secret=""), now=NOW)

    def test_the_settings_are_read_at_each_call(self, verifier, verify, refused, settings, monkeypatch):
        """Not when the module is imported: a secret set later (or changed in a test) is the one used."""
        token = id_token(claims(aud="rotated-client-id"), secret="rotated-secret")
        assert refused(token) == "signature"

        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_ID", "rotated-client-id")
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", "rotated-secret")

        assert verify(token).shop == SHOP
        assert refused(id_token()) == "signature"

    @pytest.mark.parametrize(
        "secret",
        ['["k1", "k2"]', '{"keys": ["k1"]}', "12345678901234567890", "1e5", "null", "true"],
        ids=["json-list", "json-object", "digits", "float", "null", "true"],
    )
    def test_a_secret_that_reads_as_json_is_still_one_secret(self, verify, refused, settings, monkeypatch, secret):
        """The library reads a key that parses as JSON as a set of keys: "k1" must not open the door."""
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", secret)

        assert verify(id_token(secret=secret)).shop == SHOP
        for other in ("k1", "k2", "", "None", "True"):
            assert refused(id_token(secret=other)) == "signature"


# ---------------------------------------------------------------------------
# What it leaves behind
# ---------------------------------------------------------------------------


class TestNothingIsLogged:
    def test_no_log_line_for_a_good_or_a_bad_token(self, verifier, caplog):
        caplog.set_level(logging.DEBUG)
        good = id_token()
        for token in (good, id_token(secret="another"), id_token(claims(exp=NOW - 60)), "not-a-jwt"):
            try:
                verifier.verify_shopify_id_token(token, now=NOW)
            except verifier.ShopifyIdTokenError:
                pass

        assert caplog.records == []

    def test_the_reasons_are_a_fixed_set_of_words(self, verifier):
        assert verifier.REASONS == frozenset(
            {
                "not_configured",
                "oversized",
                "malformed",
                "algorithm",
                "signature",
                "no_expiry",
                "no_not_before",
                "expired",
                "not_yet_valid",
                "audience",
                "destination",
                "issuer",
            }
        )

    def test_an_error_takes_only_one_of_them(self, verifier):
        with pytest.raises(ValueError):
            verifier.ShopifyIdTokenError("eyJhbGciOiJIUzI1NiJ9.e30.c2ln")


# ---------------------------------------------------------------------------
# Why the claims are not left to the library
# ---------------------------------------------------------------------------


class TestWhatTheLibraryAloneAccepts:
    """
    python-jose 3.5.0 (requirements.txt) asked to check everything itself, with
    jose.jwt.decode(): what the verifier's docstring says about it, next to what the verifier
    does with the same token. The verifier relies on none of it. If one of the library's
    answers here changes with an upgrade, the docstring is what to bring up to date.
    """

    @pytest.fixture
    def library(self, monkeypatch):
        """library(token) -> the claims jose.jwt.decode() accepts, its clock at NOW and the leeway given to it."""
        jose_jwt = importlib.import_module("jose.jwt")

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromtimestamp(NOW, tz)

        monkeypatch.setattr(jose_jwt, "datetime", Clock)

        def decode(token, key=CLIENT_SECRET):
            return jose_jwt.decode(token, key, algorithms=["HS256"], audience=CLIENT_ID, options={"leeway": LEEWAY})

        return decode

    def test_its_clock_is_the_one_set_here(self, library):
        jose_errors = importlib.import_module("jose.exceptions")

        assert library(id_token())["dest"] == f"https://{SHOP}"
        with pytest.raises(jose_errors.ExpiredSignatureError):
            library(id_token(claims(exp=NOW - 3600, nbf=NOW - 3660)))

    def test_a_token_that_never_expires(self, library, refused):
        token = id_token(claims(exp=ABSENT))

        assert "exp" not in library(token)
        assert refused(token) == "no_expiry"

    def test_a_token_without_nbf(self, library, refused):
        token = id_token(claims(nbf=ABSENT))

        assert "nbf" not in library(token)
        assert refused(token) == "no_not_before"

    def test_a_token_for_no_app_in_particular(self, library, refused):
        """The library is given the audience to expect, and accepts a token that names none."""
        token = id_token(claims(aud=ABSENT))

        assert "aud" not in library(token)
        assert refused(token) == "audience"

    def test_a_token_for_this_app_and_for_others(self, library, refused):
        token = id_token(claims(aud=["another-apps-client-id", CLIENT_ID]))

        assert library(token)["aud"] == ["another-apps-client-id", CLIENT_ID]
        assert refused(token) == "audience"

    def test_exp_as_text(self, library, refused):
        token = id_token(claims(exp=str(NOW + 60)))

        assert library(token)["exp"] == str(NOW + 60)
        assert refused(token) == "no_expiry"

    def test_exp_null_is_no_jwt_error(self, library, refused):
        """A TypeError: code that catches the library's JWTError answers 500 to such a token."""
        token = id_token(claims(exp=None))

        with pytest.raises(TypeError):
            library(token)
        assert refused(token) == "no_expiry"

    def test_the_second_at_which_the_leeway_ends(self, library, refused):
        token = id_token(claims(exp=NOW - LEEWAY, nbf=NOW - 60))

        assert library(token)["exp"] == NOW - LEEWAY
        assert refused(token) == "expired"

    def test_a_secret_that_reads_as_json_is_a_set_of_keys(self, library, refused, settings, monkeypatch):
        """Given the secret as text, the library accepts a token signed with a part of it."""
        secret = '["k1", "k2"]'
        monkeypatch.setattr(settings, "SHOPIFY_CLIENT_SECRET", secret)
        token = id_token(secret="k1")

        assert library(token, key=secret)["dest"] == f"https://{SHOP}"
        assert refused(token) == "signature"
