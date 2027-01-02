"""
Tests for services/audit_pdf_generator.py

The generator feeds three routes: the public prospect "free audit" PDF, the
authenticated retrospective PDF download and the "email this audit" flow.

Two bugs made every one of them fail and are pinned here:
  1. Any character outside Latin-1 (the generator's own em dash for "no value",
     or simply a product name with curly quotes, a trade mark sign or emoji) raised
     FPDFUnicodeEncodingException from fpdf2's built-in Helvetica font.
  2. fpdf2's output() returns a bytearray, which Starlette's Response rejects
     ("'bytearray' object has no attribute 'encode'").
"""

import re
import time
import unicodedata
import uuid
import zlib
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import patch

import pytest
from starlette.responses import Response

import services.audit_pdf_generator as pdf_module
from schemas.retrospective_audit import AuditSummary, RetrospectiveAuditResponse, SKUAuditResult
from services.audit_pdf_generator import AuditPDF, _to_core_font_text, generate_audit_pdf

# ---------------------------------------------------------------------------
# Reading back what a PDF draws
# ---------------------------------------------------------------------------

_STREAM = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.DOTALL)
_SHOWN = re.compile(rb"\(((?:[^()\\]|\\.)*)\)\s*Tj")


def drawn_text(pdf: bytes) -> list[str]:
    """Every string the PDF draws, in order (fpdf2 emits one `(text) Tj` per cell/line)."""
    shown: list[str] = []
    for raw in _STREAM.findall(pdf):
        try:
            # Not zlib.decompress(): the pattern takes a checksum's last byte for the line end when it is "\r".
            content = zlib.decompressobj().decompress(raw)
        except zlib.error:
            continue  # not a compressed content stream (fonts, images)
        for chunk in _SHOWN.findall(content):
            text = re.sub(rb"\\(.)", rb"\1", chunk)  # undo PDF string escapes
            shown.append(text.decode("latin-1"))
    return shown


def footer_pages(shown: list[str]) -> list[tuple[int, int]]:
    """(page number, page total) per footer. fpdf2 draws the {nb} total as its own fragment."""
    pages = []
    for index, line in enumerate(shown):
        match = re.search(r"\|  Page (\d+)/$", line)
        if match:
            pages.append((int(match.group(1)), int(shown[index + 1])))
    return pages


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _sku(name: str, *, gap_type: str = "overpriced", impact: str = "750.00") -> SKUAuditResult:
    overpriced = gap_type == "overpriced"
    underpriced = gap_type == "underpriced"
    return SKUAuditResult(
        product_id=uuid.uuid4(),
        product_name=name,
        sku="SKU-1",
        category=None,
        current_price=Decimal("49.99"),
        current_competitor_avg=Decimal("39.99") if gap_type != "no_data" else None,
        current_gap_percent=Decimal("25.0") if gap_type != "no_data" else None,
        competitor_count=3,
        competitor_names=[],
        days_overpriced=30 if overpriced else 0,
        avg_overpriced_gap_percent=Decimal("25.0") if overpriced else None,
        estimated_lost_revenue=Decimal(impact) if overpriced else Decimal("0"),
        days_underpriced=30 if underpriced else 0,
        avg_underpriced_gap_percent=Decimal("-10.0") if underpriced else None,
        estimated_missed_margin=Decimal(impact) if underpriced else Decimal("0"),
        days_aligned=30 if gap_type == "aligned" else 0,
        total_estimated_impact=Decimal(impact),
        daily_gaps=[],
    )


def _audit(
    skus: list[SKUAuditResult],
    *,
    avg_overpriced_gap_percent: Decimal | None = None,
    methodology: str = "Compared against catalog-wide averages.",
) -> RetrospectiveAuditResponse:
    now = datetime.now(UTC)
    total = sum((s.total_estimated_impact for s in skus), Decimal("0"))
    return RetrospectiveAuditResponse(
        id=uuid.uuid4(),
        user_id=uuid.uuid4(),
        created_at=now,
        summary=AuditSummary(
            total_products_analyzed=len(skus),
            lookback_days=30,
            analysis_period_start=now,
            analysis_period_end=now,
            assumed_daily_units=4,
            total_estimated_impact=total,
            total_lost_revenue=sum((s.estimated_lost_revenue for s in skus), Decimal("0")),
            total_missed_margin=sum((s.estimated_missed_margin for s in skus), Decimal("0")),
            avg_days_overpriced=Decimal("30"),
            avg_days_underpriced=Decimal("0"),
            avg_overpriced_gap_percent=avg_overpriced_gap_percent,
            top_loss_products=[s.product_name for s in skus[:5]],
            monthly_projected_loss=total,
            annual_projected_loss=total * 12,
        ),
        sku_results=skus,
        methodology=methodology,
    )


# ---------------------------------------------------------------------------
# generate_audit_pdf
# ---------------------------------------------------------------------------


class TestGenerateAuditPdf:
    def test_returns_real_bytes_that_look_like_a_pdf(self):
        pdf = generate_audit_pdf(_audit([_sku("Blue Widget")], avg_overpriced_gap_percent=Decimal("25.0")))

        # bytes, not bytearray: the routes hand this straight to starlette's Response.
        assert type(pdf) is bytes
        assert pdf.startswith(b"%PDF-")
        assert b"%%EOF" in pdf[-1024:]

    def test_output_is_accepted_by_starlette_response(self):
        pdf = generate_audit_pdf(_audit([_sku("Blue Widget")]))

        response = Response(content=pdf, media_type="application/pdf")

        assert response.body == pdf

    def test_draws_the_report_content(self):
        pdf = generate_audit_pdf(_audit([_sku("Blue Widget")], avg_overpriced_gap_percent=Decimal("25.0")))

        shown = drawn_text(pdf)

        assert "Retrospective Pricing Audit" in shown
        assert "Blue Widget" in shown  # table row
        assert "1. Blue Widget" in shown  # highest-impact list
        assert "$750" in shown  # headline impact
        assert "Estimated pricing gap over 30 days, assuming 4 sales a day of each product" in shown
        assert "Avg overpriced: +25.0%" in shown
        assert footer_pages(shown) == [(1, 1)]  # the {nb} placeholder was replaced by the real total
        assert not any("{nb}" in line for line in shown)

    def test_the_amounts_name_another_currency(self):
        skus = [_sku("Blue Widget"), _sku("Red Widget")]
        skus[0].currency, skus[1].currency = "EUR", "GBP"
        audit = _audit(skus)
        audit.summary.currency, audit.summary.products_in_other_currencies = "EUR", 1

        shown = drawn_text(generate_audit_pdf(audit))

        assert any(line.endswith(" EUR") for line in shown) and any(line.endswith(" GBP") for line in shown)
        assert "Products sold in another currency, not counted: 1" in shown
        assert not any("$" in line for line in shown)

    def test_missing_average_gap_is_drawn_as_a_hyphen(self):
        """
        The prospect route always passes avg_overpriced_gap_percent=None, which the
        generator renders as an em dash. Helvetica cannot draw one: this used to
        raise FPDFUnicodeEncodingException and turn every prospect PDF into a 500.
        """
        pdf = generate_audit_pdf(_audit([_sku("Blue Widget")], avg_overpriced_gap_percent=None))

        assert "Avg overpriced: -" in drawn_text(pdf)

    @pytest.mark.parametrize(
        ("name", "drawn_as"),
        [
            ("Caf\u00e9 \u201cDeluxe\u201d Grinder\u2122", 'Caf\u00e9 "Deluxe" Grinder(TM)'),
            ("Men\u2019s Jacket \u2013 Navy \u2014 XL", "Men's Jacket - Navy - XL"),
            ("\u65e5\u672c\u8a9e\u306e\u5546\u54c1", "??????"),  # CJK
            ("Rocket \U0001f680 Launch Kit \u2764\ufe0f", "Rocket ? Launch Kit ?"),  # emoji + variation selector
            ("Erd\u0151s Number Mug", "Erdos Number Mug"),  # accent with no Latin-1 form
            ("\u041a\u0440\u043e\u0441\u0441\u043e\u0432\u043a\u0438", "?????????"),  # Cyrillic
            ("Collier C\u0153ur", "Collier Coeur"),
            ("Two\nLine\tName\x00", "Two Line Name"),  # control characters never reach the page
        ],
    )
    def test_product_names_outside_latin1_are_drawn_readably(self, name, drawn_as):
        audit = _audit([_sku(name)], methodology="Method \u2013 covers \u201ceverything\u201d \u2026")

        shown = drawn_text(generate_audit_pdf(audit))

        assert drawn_as in shown  # table row
        assert f"1. {drawn_as}" in shown  # highest-impact list
        assert 'Method - covers "everything" ...' in shown  # multi_cell goes through the same path

    def test_long_names_are_trimmed_to_the_product_column(self):
        long_name = "Extra Wide WWWWWWWW Product Name That Keeps Going And Going " * 4
        trade_marks = "Brand" + "\u2122" * 12  # one character becomes four when mapped

        pdf_doc = AuditPDF()
        pdf_doc.add_page()
        pdf_doc.set_font("Helvetica", "", 8)
        product_column = 52

        for raw in (long_name, trade_marks):
            fitted = pdf_doc.fit_text(raw, product_column)
            assert fitted.endswith("...")
            assert pdf_doc.get_string_width(fitted) <= product_column - 2 * pdf_doc.c_margin

        assert pdf_doc.fit_text("Short name", product_column) == "Short name"

        shown = drawn_text(generate_audit_pdf(_audit([_sku(long_name)])))
        assert any(line.startswith("Extra Wide") and line.endswith("...") for line in shown)

    def test_every_row_is_drawn_and_the_report_paginates(self):
        kinds = ["overpriced", "underpriced", "aligned", "no_data"]
        skus = [_sku(f"Product {i:03d}", gap_type=kinds[i % 4], impact=str(50 * (i + 1))) for i in range(80)]

        shown = drawn_text(generate_audit_pdf(_audit(skus)))

        for i in range(80):
            assert f"Product {i:03d}" in shown
        pages = footer_pages(shown)
        total = pages[0][1]
        assert total >= 3
        assert pages == [(number, total) for number in range(1, total + 1)]

    def test_normalize_text_is_the_single_choke_point(self):
        """If fpdf2 ever stops routing a text call through normalize_text, this fails."""
        pdf_doc = AuditPDF()

        assert pdf_doc.normalize_text("a \u2014 b \u65e5") == "a - b ?"


# ---------------------------------------------------------------------------
# AuditPDF.fit_text
# ---------------------------------------------------------------------------
#
# fit_text() used to drop one character at a time and measure the whole string
# again after each: quadratic in the length of the name. A request the public
# prospect route accepts (1000 products, 500-character names) cost minutes of CPU,
# and the two authenticated PDF routes run the generator on the event loop.
#
# It then trimmed in one pass but still made the whole name drawable first, and
# that costs microseconds per character outside Latin-1: the same request, with
# names of 500 Arabic ligatures, took eight times as long as with ASCII names.
# Now it takes a name 64 characters at a time and stops when the cell is full.
#
# What it still did to the whole name, normalising it, sorts a run of combining marks
# with an insertion sort: names of 500 marks that stand for two each (U+0344, U+0F75)
# cost 7 ms each, a PDF of 1,000 such rows 4 s. A name that is not in NFC already has
# its runs of marks cut to 30 first, Unicode's own limit for text written to be read.

SUFFIX = "..."
NARROWEST = "'"  # Helvetica's narrowest glyph: nothing fills a cell with more characters


def _marks(count: int) -> str:
    """`count` combining marks that stand for two each (U+0344, U+0F75), in the order normalising takes longest to sort."""
    first = 3 * count // 7
    return "\N{COMBINING GREEK DIALYTIKA TONOS}" * first + "\N{TIBETAN VOWEL SIGN UU}" * (count - first)


ACUTE = "\N{COMBINING ACUTE ACCENT}"
CEDILLA = "\N{COMBINING CEDILLA}"
DIAERESIS = "\N{COMBINING DIAERESIS}"
DOT_BELOW = "\N{COMBINING DOT BELOW}"
DIALYTIKA_TONOS = "\N{COMBINING GREEK DIALYTIKA TONOS}"  # two marks once decomposed
TIBETAN_UU = "\N{TIBETAN VOWEL SIGN UU}"  # two marks once decomposed, and no mark itself


def _page(font_size: int) -> AuditPDF:
    pdf_doc = AuditPDF()
    pdf_doc.add_page()
    pdf_doc.set_font("Helvetica", "", font_size)
    return pdf_doc


def _fit_counting_measurements(pdf_doc: AuditPDF, text: str, width: float) -> tuple[str, list[int]]:
    """fit_text(), plus the length of every string it had measured."""
    with patch.object(pdf_doc, "get_string_width", wraps=pdf_doc.get_string_width) as measure:
        fitted = pdf_doc.fit_text(text, width)
    return fitted, [len(call.args[0]) for call in measure.call_args_list]


def _fit_counting_pieces(pdf_doc: AuditPDF, name: str, width: float) -> tuple[str, list[str]]:
    """fit_text(), plus the pieces of `name` it had made drawable when it stopped."""
    make_drawable = pdf_module._core_font_pieces
    taken: dict[int, list[str]] = {}

    def counted(text):
        pieces = taken.setdefault(id(text), [])
        for piece in make_drawable(text):
            pieces.append(piece)
            yield piece

    with patch.object(pdf_module, "_core_font_pieces", side_effect=counted):
        fitted = pdf_doc.fit_text(name, width)
    return fitted, taken[id(name)]  # the other calls are for the short strings it measured


def _fit_the_long_way(pdf_doc: AuditPDF, text: str, width: float) -> str:
    """What fit_text() must return: make the whole name drawable, then trim it."""
    line = " ".join(_to_core_font_text(text).split())
    available = width - 2 * pdf_doc.c_margin
    if pdf_doc.get_string_width(line) <= available:
        return line
    budget = available - pdf_doc.get_string_width(SUFFIX)
    used = 0.0
    kept = 0
    for char in line:
        used += pdf_doc.get_string_width(char)
        if used > budget:
            break
        kept += 1
    return line[:kept].rstrip() + SUFFIX


class TestFitText:
    # (font size, cell width in mm): the product column and the "highest impact" list.
    CELLS = [(8, 52), (9, 175)]

    @pytest.mark.parametrize(("font_size", "width"), CELLS)
    @pytest.mark.parametrize(
        "name",
        [
            ("Extra Wide Product Name That Keeps Going And Going " * 40)[:2000],
            "W" * 2000,
            "i" * 2000,
            NARROWEST * 2000,
            "\u2122" * 500,  # each one is drawn as "(TM)": 2,000 characters by the time it is measured
            "\u65e5\u672c\u8a9e\u306e\u5546\u54c1" * 334,  # 2,004 characters, each drawn as "?"
            "word " * 400,
        ],
    )
    def test_long_name_is_trimmed_with_a_bounded_amount_of_measuring(self, name, font_size, width):
        pdf_doc = _page(font_size)
        available = width - 2 * pdf_doc.c_margin
        drawn = " ".join(_to_core_font_text(name).split())  # what fit_text() works on
        assert len(drawn) >= 1999
        # No cell holds more characters than it holds of the narrowest glyph.
        cell_capacity = available / pdf_doc.get_string_width(NARROWEST)

        fitted, measured = _fit_counting_measurements(pdf_doc, name, width)

        # The result: the start of the name, cut where the cell ends and not before.
        assert fitted.endswith(SUFFIX)
        assert drawn.startswith(fitted.removesuffix(SUFFIX))
        assert pdf_doc.get_string_width(fitted) <= available + 1e-6
        one_more_character = pdf_doc.get_string_width("W ")  # the widest glyph in these names, after a space
        assert pdf_doc.get_string_width(fitted) > available - one_more_character
        # The work: bounded by what the cell can hold, not by the length of the name.
        # (The old loop made about 1,900 measurements of about 2,000,000 characters here.)
        # One measurement per character kept, one per piece taken, and the suffix.
        pieces_to_fill_the_cell = cell_capacity / pdf_module._PIECE_CHARS + 1
        assert len(measured) <= cell_capacity + pieces_to_fill_the_cell + 2
        assert sum(measured) <= 5 * (cell_capacity + pdf_module._PIECE_CHARS)

    @pytest.mark.parametrize(
        ("name", "drawn"),
        [
            ("Blue Widget", "Blue Widget"),
            ("A", "A"),
            ("", ""),
            ("Caf\u00e9 Cr\u00e8me", "Caf\u00e9 Cr\u00e8me"),
            ("Brand\u2122", "Brand(TM)"),  # mapped for the font, not trimmed
            ("  Two\nLine\tName ", "Two Line Name"),  # one line, single spaces
        ],
    )
    def test_short_name_is_returned_untrimmed(self, name, drawn):
        assert _page(8).fit_text(name, 52) == drawn

    @pytest.mark.parametrize(("font_size", "width"), CELLS)
    def test_trimming_starts_exactly_where_the_cell_ends(self, font_size, width):
        pdf_doc = _page(font_size)
        available = width - 2 * pdf_doc.c_margin
        fits = "W" * int(available / pdf_doc.get_string_width("W"))

        assert pdf_doc.fit_text(fits, width) == fits
        one_more = pdf_doc.fit_text(fits + "W", width)
        assert one_more.endswith(SUFFIX)
        assert 0 < one_more.count("W") < len(fits)  # the suffix needs room too
        assert pdf_doc.get_string_width(one_more) <= available + 1e-6

    def test_no_space_is_left_in_front_of_the_suffix(self):
        assert _page(8).fit_text("a " * 200, 52) == "a " * 19 + "a..."  # the cut falls right after a space

    @pytest.mark.parametrize(("font_size", "width"), CELLS)
    @pytest.mark.parametrize(
        "character",
        [
            "ﷺ",  # an Arabic ligature: the dearest character to map (it unfolds into 18)
            "日",
            "\U0001f680",
            "é",
            "™",  # becomes "(TM)" before the name is cut into pieces
            "W",
            NARROWEST,
        ],
    )
    def test_only_as_much_of_a_long_name_is_made_drawable_as_the_cell_can_show(self, character, font_size, width):
        pdf_doc = _page(font_size)
        available = width - 2 * pdf_doc.c_margin
        name = character * 500

        fitted, pieces = _fit_counting_pieces(pdf_doc, name, width)

        # The result is what it always was ...
        assert fitted == _fit_the_long_way(pdf_doc, name, width)
        assert fitted.endswith(SUFFIX)
        assert pdf_doc.get_string_width(fitted) <= available + 1e-6
        # ... from the pieces that fill the cell, and no further: the last piece taken is
        # the first one with which the name no longer fitted.
        assert pdf_doc.get_string_width("".join(pieces)) > available
        assert pdf_doc.get_string_width("".join(pieces[:-1])) <= available
        assert all(len(piece) <= pdf_module._PIECE_CHARS for piece in pieces)
        assert len(pieces) < 500 / pdf_module._PIECE_CHARS  # not the whole name

    def test_500_ligatures_cost_one_piece_in_the_product_column(self):
        """The request that took eight times as long as an ASCII one: 64 characters mapped, not 500."""
        _fitted, pieces = _fit_counting_pieces(_page(8), "ﷺ" * 500, 52)
        assert [len(piece) for piece in pieces] == [64]

        _fitted, pieces = _fit_counting_pieces(_page(9), "ﷺ" * 500, 175)
        assert [len(piece) for piece in pieces] == [64, 64]

    @pytest.mark.parametrize(
        ("name", "drawn"),
        [
            (_marks(500), ""),
            ("a" + _marks(499), "ä"),  # the letter takes the first mark it can, as before
        ],
    )
    def test_500_marks_that_stand_for_two_each_cost_what_a_name_that_draws_nothing_costs(self, name, drawn):
        """
        They draw nothing, so fit_text() reads them to the end (see the next tests): 7 ms a
        name, normalising, before; now about as much as 500 accents that stand for one.
        """
        narrow, wide = _page(8), _page(9)
        assert narrow.fit_text(name, 52) == drawn
        assert wide.fit_text(name, 175) == drawn

        started = time.thread_time()
        for _ in range(100):
            narrow.fit_text(name, 52)
            wide.fit_text(name, 175)
        spent = time.thread_time() - started

        assert spent < 0.25  # 0.7 s before

    # Names built so that spaces, characters that draw nothing and characters that
    # become several fall on either side of a 64-character piece boundary.
    @pytest.mark.parametrize(("font_size", "width"), [*CELLS, (8, 12), (8, 400)])
    @pytest.mark.parametrize("pad", [62, 63, 64, 65, 127, 128, 129])
    def test_taking_a_name_in_pieces_changes_nothing_about_the_result(self, pad, font_size, width):
        pdf_doc = _page(font_size)
        names = [
            "é" * pad + " " + "x" * 80,
            "é" * pad + "‍ " * 40 + "tail",
            "​" * pad + "é Visible name",
            " " * pad + "é" + " " * pad + "name",
            "é" + "a " * pad,
            "日" * pad + "\n\t " + "日" * pad,
            "™" * pad + " œﬁ" * 30,
            "iï" * pad,
            "\x00́" * pad + "été",
        ]

        for name in names:
            assert pdf_doc.fit_text(name, width) == _fit_the_long_way(pdf_doc, name, width), repr(name)

    @pytest.mark.parametrize(
        ("name", "drawn"),
        [
            ("‍" * 300 + "Visible name", "Visible name"),  # zero-width joiners draw nothing
            ("\x00" * 200 + "été", "été"),
            ("́" * 499 + "A", "A"),
            (" \n\t" * 150 + "über", "über"),
            ("‍" * 500, ""),
            (_marks(499) + "A", "A"),
            ("x" + _marks(498) + "A", "xA"),
        ],
    )
    def test_name_that_is_mostly_characters_that_draw_nothing_is_read_to_its_end(self, name, drawn):
        assert _page(8).fit_text(name, 52) == drawn


# ---------------------------------------------------------------------------
# _to_core_font_text
# ---------------------------------------------------------------------------


class TestToCoreFontText:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Plain ASCII 123", "Plain ASCII 123"),
            # already Latin-1, including the no-break space: untouched
            ("Caf\u00e9 cr\u00e8me \u00a315\u00a0\u00d7 2", "Caf\u00e9 cr\u00e8me \u00a315\u00a0\u00d7 2"),
            ("7\u201314 days \u2014 est.", "7-14 days - est."),
            ("\u201cQuoted\u201d and \u2018single\u2019", "\"Quoted\" and 'single'"),
            ("Men\u2019s", "Men's"),
            ("Wait\u2026", "Wait..."),
            ("Brand\u2122", "Brand(TM)"),
            ("\u20ac20", "EUR20"),
            ("a\u202fb\u2009c", "a b c"),
            ("C\u0153ur \u0152uvre", "Coeur OEuvre"),
            ("Erd\u0151s", "Erdos"),
            ("e\u0301clair", "\u00e9clair"),  # decomposed accent recomposes to Latin-1
            ("\ufb01ne", "fine"),  # ligature unfolds
            ("\u65e5\u672c", "??"),
            ("\ud55c\uad6d\uc5b4", "???"),  # one "?" per Hangul syllable, not one per jamo
            # Half-width katakana with its voiced-sound mark. The mark is a letter that unfolds
            # into a bare accent: nothing is left of it, and it is still one "?".
            ("\uff76\uff9e \uff8a\uff9f", "?? ??"),
            ("Go \U0001f680", "Go ?"),
            ("\u2764\ufe0f", "?"),  # variation selector is dropped, not a second "?"
            ("tab\there", "tab here"),
            ("line one\r\nline two", "line one\nline two"),  # newline kept for multi_cell, CR dropped
            ("nul\x00 esc\x1b c1\x85\x99", "nul esc c1"),  # control characters, incl. the C1 block
            ("", ""),
        ],
    )
    def test_mapping(self, raw, expected):
        assert _to_core_font_text(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "\u65e5\u672c\u8a9e",
            "\U0001f468\u200d\U0001f469\u200d\U0001f467",
            "\u0627\u0644\u0639\u0631\u0628\u064a\u0629",
            "x\u0301\u0302y",
            "\ufdfa",  # decomposes into 18 Arabic characters
        ],
    )
    def test_result_is_latin1_and_never_longer_than_the_input(self, raw):
        mapped = _to_core_font_text(raw)

        mapped.encode("latin-1")
        assert len(mapped) <= len(raw)

    def test_is_idempotent(self):
        once = _to_core_font_text("Caf\u00e9 \u2014 \u65e5\u672c \u2122 \u0153")

        assert _to_core_font_text(once) == once

    def test_every_character_is_mapped_as_the_rules_spelled_out_slowly_map_it(self):
        """
        The mapping takes shortcuts (no exception per character, no decomposition for a
        character that has none). They must not change what any character becomes.
        """
        sample = [chr(code) for code in range(0x3000)] + [chr(code) for code in range(0x3000, 0x110000, 97)]
        sample += ["ﾞ", "ﾟ"]  # the only two characters that unfold into nothing but an accent

        different = [f"U+{ord(char):04X}" for char in sample if _to_core_font_text(char) != _spelled_out(char)]
        assert different == []
        different = [
            f"U+{ord(char):04X}"
            for char in sample
            if _to_core_font_text(f"a{char}e\u0301 {char}z") != _spelled_out(f"a{char}e\u0301 {char}z")
        ]
        assert different == []

    @pytest.mark.parametrize(
        "text",
        [
            unicodedata.normalize("NFD", "Phở Bò Việt Nam Đặc Biệt"),  # as macOS stores names
            unicodedata.normalize("NFD", "Crème brûlée über alles"),
            "a" + (ACUTE + CEDILLA + DIAERESIS) * 10 + "b",  # 30 marks on one letter, the most any text has
            "o" + (DOT_BELOW + ACUTE) * 15 + " x",
            "c" + ACUTE * 29 + CEDILLA,  # the cedilla still moves in front of all 29
            "Z" + ("\N{COMBINING COMMA ABOVE RIGHT}\N{COMBINING GRAVE ACCENT}" + ACUTE) * 6 + "algo",
            # Tibetan, with a vowel sign that stands for two marks
            "\N{TIBETAN LETTER BA}\N{TIBETAN VOWEL SIGN O}\N{TIBETAN LETTER DA} \N{TIBETAN LETTER KA}" + TIBETAN_UU,
            # Long runs of letters that come after U+0300, in names that are not in NFC
            "日本語の商品" * 10 + " Cafe" + ACUTE,
            "Кроссовки " * 6 + "и" + "\N{COMBINING BREVE}",
        ],
    )
    def test_names_with_up_to_30_marks_in_a_row_are_mapped_as_normalising_the_whole_name_maps_them(self, text):
        assert not unicodedata.is_normalized("NFC", text)  # so the runs are counted
        assert _to_core_font_text(text) == _spelled_out(text)

    def test_marks_past_30_in_a_row_are_left_out_before_normalising(self):
        """Counted as normalising decomposes them, from the last character that is no mark."""
        cut = pdf_module._marks_cut_short
        assert cut("e" + ACUTE * 40 + "x") == "e" + ACUTE * 30 + "x"
        assert cut(DIALYTIKA_TONOS * 20) == DIALYTIKA_TONOS * 15  # two marks each
        assert cut(TIBETAN_UU * 40 + "b" + TIBETAN_UU * 3) == TIBETAN_UU * 15 + "b" + TIBETAN_UU * 3
        assert cut(("a" + ACUTE * 30) * 3) == ("a" + ACUTE * 30) * 3
        assert cut("日本 " + ACUTE * 31) == "日本 " + ACUTE * 30
        assert _to_core_font_text("e" + ACUTE * 40 + "x") == "éx"

    @pytest.mark.parametrize("length", [0, 1, 63, 64, 65, 128, 1000])
    def test_text_of_any_length_comes_back_whole(self, length):
        """It is put together from 64-character pieces."""
        text = ("\u00e9 \u65e5\u2122x" * 200)[:length]

        assert _to_core_font_text(text) == _spelled_out(text)
        assert "".join(pdf_module._core_font_pieces(text)) == _to_core_font_text(text)
        assert len(list(pdf_module._core_font_pieces(text))) >= 1  # even of nothing: fit_text() relies on it


def _is_latin1(text: str) -> bool:
    try:
        text.encode("latin-1")
    except UnicodeEncodeError:
        return False
    return True


def _spelled_out(text: str) -> str:
    """_to_core_font_text() the slow way, one rule after the other as the module describes them."""
    text = unicodedata.normalize("NFC", text).translate(pdf_module._CORE_FONT_REPLACEMENTS)
    drawn: list[str] = []
    for char in text:
        category = unicodedata.category(char)
        if category == "Cc":  # control characters carry no text; a newline is a line break
            if char == "\n":
                drawn.append(char)
        elif _is_latin1(char):
            drawn.append(char)
        elif category not in ("Mn", "Me", "Cf"):  # accents, enclosing marks and format characters draw nothing
            base = "".join(part for part in unicodedata.normalize("NFKD", char) if not unicodedata.combining(part))
            drawn.append(base if base and _is_latin1(base) else "?")
    return "".join(drawn)
