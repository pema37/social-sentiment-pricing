"""
AuditEmailService: the HTML body of the audit e-mail.

The store name, the personal note and the sender's name are typed by a signed-in
user; the mail goes to an address of that user's choosing under the ActualPrice
brand. Before these tests the three values were put into the markup as they came,
so a user could add links, images or styling to a branded message.
"""

import re

import pytest

from services.notification.audit_email_service import AuditEmailService

DEMO_LINK = '<a href="https://cal.com/actualprice/demo"'

HOSTILE = [
    '<a href="https://evil.example/login">Sign in to see your report</a>',
    '<img src="https://evil.example/pixel.gif">',
    "<script>alert(1)</script>",
    '</p></div><div style="position:fixed;top:0">Your account is suspended',
    '"><iframe src="https://evil.example">',
    "<style>body{display:none}</style>",
]


def _html(**overrides) -> str:
    values = {
        "store_name": "Cool Store",
        "headline_impact": "$12,400",
        "assumed_daily_units": 5,
        "lookback_days": 90,
        "sender_name": "Dana",
        "personal_note": "Happy to walk you through it.",
    }
    values.update(overrides)
    return AuditEmailService()._build_html(**values)


def _tags(document: str) -> list[str]:
    return re.findall(r"<\s*/?\s*([a-zA-Z][a-zA-Z0-9]*)", document)


BASELINE_TAGS = _tags(_html())


@pytest.mark.parametrize("field", ["store_name", "personal_note", "sender_name"])
@pytest.mark.parametrize("value", HOSTILE)
def test_markup_typed_by_the_user_is_shown_as_text(field, value):
    document = _html(**{field: value})

    # No element was added or closed: the mail has exactly the tags of an ordinary one.
    assert _tags(document) == BASELINE_TAGS
    # ... and the only link is still our own.
    assert document.count("<a ") == 1
    assert DEMO_LINK in document
    assert 'href="https://evil.example' not in document
    assert 'src="https://evil.example' not in document
    assert value not in document


@pytest.mark.parametrize(
    ("field", "value", "shown_as"),
    [
        ("store_name", "Müller & Söhne", "Müller &amp; Söhne"),
        ("store_name", 'The "Best" Shop', "The &quot;Best&quot; Shop"),
        ("personal_note", "Prices < competitors > margins", "Prices &lt; competitors &gt; margins"),
        ("sender_name", "Zoë O'Neil", "Zoë O&#x27;Neil"),
    ],
)
def test_ordinary_text_with_special_characters_is_kept_readable(field, value, shown_as):
    assert shown_as in _html(**{field: value})


def test_headline_is_escaped_too():
    document = _html(headline_impact="<b>$1</b>")

    assert _tags(document) == BASELINE_TAGS
    assert "&lt;b&gt;$1&lt;/b&gt;" in document


def test_missing_note_and_sender_fall_back_to_the_fixed_text():
    document = _html(personal_note=None, sender_name=None)

    assert "The ActualPrice Team" in document
    assert "border-left: 3px solid #1e40af" not in document  # the note block is left out


def test_plain_text_part_keeps_the_text_as_typed():
    plain = AuditEmailService()._build_plain(
        store_name="Müller & Söhne",
        headline_impact="$12,400",
        assumed_daily_units=5,
        lookback_days=90,
        sender_name="Zoë O'Neil",
        personal_note="Prices < competitors",
    )

    assert "Müller & Söhne" in plain
    assert "Zoë O'Neil" in plain
    assert "Prices < competitors" in plain
