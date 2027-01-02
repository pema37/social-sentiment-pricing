"""
Retrospective Audit PDF Generator

Generates a professional PDF report from a RetrospectiveAuditResponse.
This is the "Free Pricing Audit" that gets emailed to prospects.

Uses fpdf2 (no system deps, Railway-safe).
"""

import unicodedata
from collections.abc import Iterator
from datetime import UTC, datetime
from decimal import Decimal

from fpdf import FPDF

from schemas.retrospective_audit import (
    RetrospectiveAuditResponse,
    SKUAuditResult,
)
from services.price_text import amount_text

# ── Helpers ───────────────────────────────────────────────────


def _fmt_pct(value: Decimal | str | None) -> str:
    if value is None:
        return "—"
    num = float(value) if isinstance(value, (Decimal, str)) else value
    sign = "+" if num >= 0 else ""
    return f"{sign}{num:.1f}%"


def _fmt_date(iso_str: str | datetime) -> str:
    if isinstance(iso_str, datetime):
        return iso_str.strftime("%b %d, %Y")
    try:
        return datetime.fromisoformat(str(iso_str).replace("Z", "+00:00")).strftime("%b %d, %Y")
    except Exception:
        return str(iso_str)


# This module writes text with fpdf2's built-in Helvetica through a Latin-1 code
# path (FPDF.core_fonts_encoding), and fpdf2 raises FPDFUnicodeEncodingException
# for anything outside it. Product, store and company names come straight from
# merchants' catalogues and routinely contain typographic punctuation, accents
# outside Latin-1, CJK text or emoji, which used to turn the whole report into a
# 500. Map the common cases to close ASCII equivalents and degrade whatever is
# left to "?" so a report is always produced.
_CORE_FONT_REPLACEMENTS = str.maketrans(
    {
        "\u2010": "-",  # hyphen
        "\u2011": "-",  # non-breaking hyphen
        "\u2012": "-",  # figure dash
        "\u2013": "-",  # en dash
        "\u2014": "-",  # em dash
        "\u2212": "-",  # minus sign
        "\u2018": "'",  # left single quote
        "\u2019": "'",  # right single quote / apostrophe
        "\u201a": "'",  # low single quote
        "\u2032": "'",  # prime
        "\u201c": '"',  # left double quote
        "\u201d": '"',  # right double quote
        "\u201e": '"',  # low double quote
        "\u2033": '"',  # double prime
        "\u2039": "<",  # single left angle quote
        "\u203a": ">",  # single right angle quote
        "\u2026": "...",  # ellipsis
        "\u2022": "*",  # bullet
        "\u2122": "(TM)",  # trade mark
        "\u20ac": "EUR",  # euro sign
        "\u0152": "OE",  # capital ligature OE (no Unicode decomposition)
        "\u0153": "oe",  # small ligature oe
        "\u0192": "f",  # f with hook
        "\u2009": " ",  # thin space
        "\u202f": " ",  # narrow no-break space
        "\u200b": "",  # zero-width space
        "\t": " ",  # tab: a single-line cell cannot honour it
    }
)


_LATIN1_LAST = "\xff"
# fit_text() takes a name this many characters at a time and stops when its cell is full.
_PIECE_CHARS = 64
# How many combining marks in a row a name keeps for normalising: Unicode's own limit for
# text that is not made up to be costly (UAX #15, "Stream-Safe Text Format"), counted as
# NFC decomposes the marks. Normalising puts a run of marks in order with an insertion sort,
# in time quadratic in the run's length: 1,000 pasted names of 500 marks that stand for two
# each (U+0344, U+0F75) cost 4 s of CPU per PDF. Marks past the limit are dropped. They
# would draw nothing anyway (_map_to_core_font drops all but 26 spacing marks, each a "?"),
# and no name written for a reader has any.
_MAX_MARKS_IN_A_ROW = 30
# U+0300: every character before it is a starter whose decomposition starts with one.
_FIRST_COMBINING_MARK = "\N{COMBINING GRAVE ACCENT}"


def _normalised(text: str) -> tuple[str, bool]:
    """`text` normalised and through the replacement table (linear steps), and whether it is drawable as it is."""
    # NFC first so "e" + combining accent becomes the single Latin-1 "é". Text that is in
    # NFC already, nearly all of it, is found so in linear time and left as it is; any
    # other text has its runs of marks cut short first (see _MAX_MARKS_IN_A_ROW).
    if not unicodedata.is_normalized("NFC", text):
        text = unicodedata.normalize("NFC", _marks_cut_short(text))
    text = text.translate(_CORE_FONT_REPLACEMENTS)
    return text, text.isascii() and text.isprintable()


def _marks_cut_short(text: str) -> str:
    """`text` with every run of combining marks cut after _MAX_MARKS_IN_A_ROW of them, counted as NFC decomposes them."""
    kept: list[str] = []
    marks = 0
    for char in text:
        if char < _FIRST_COMBINING_MARK:
            marks = 0
        else:
            decomposed = unicodedata.normalize("NFD", char)  # one character: a few at most
            if not unicodedata.combining(decomposed[0]):
                marks = 0
            else:
                marks += len(decomposed)
                if marks > _MAX_MARKS_IN_A_ROW:
                    continue
        kept.append(char)
    return "".join(kept)


def _to_core_font_text(text: str) -> str:
    """Return `text` using only characters the built-in PDF fonts can draw."""
    text, drawable_as_it_is = _normalised(text)
    return text if drawable_as_it_is else _map_to_core_font(text)


def _core_font_pieces(text: str) -> Iterator[str]:
    """_to_core_font_text(), _PIECE_CHARS characters at a time: the caller may stop early."""
    text, drawable_as_it_is = _normalised(text)
    for start in range(0, max(len(text), 1), _PIECE_CHARS):  # at least one piece, even if empty
        piece = text[start : start + _PIECE_CHARS]
        yield piece if drawable_as_it_is else _map_to_core_font(piece)


def _map_to_core_font(text: str) -> str:
    """Map each character on its own (no character changes what its neighbours become)."""
    safe: list[str] = []
    for char in text:
        if char <= _LATIN1_LAST:
            # Control characters (NUL, ESC, CR, and the C1 block U+0080-U+009F, which the
            # PDF font would draw as stray cp1252 glyphs) carry no text. A newline is the
            # one exception: multi_cell() uses it as a line break.
            is_control = char < " " or "\x7f" <= char <= "\x9f"
            if not is_control or char == "\n":
                safe.append(char)
        # Invisible leftovers: stray accents, emoji variation selectors, joiners.
        elif unicodedata.category(char) not in ("Mn", "Me", "Cf"):
            safe.append(_latin1_base(char))
    return "".join(safe)


def _latin1_base(char: str) -> str:
    """
    What a character outside Latin-1 is drawn as.

    Keep the base letter of accents Latin-1 lacks ("ő" -> "o") and unfold compatibility
    forms ("ﬁ" -> "fi"). Anything else is exactly one "?" per input character, whatever
    it decomposes into (a Hangul syllable is three code points after NFKD), so the
    caller's length limits still hold.
    """
    if not unicodedata.decomposition(char):
        return "?"  # nothing to unfold: CJK, emoji, and Hangul (whose jamo are not Latin-1 either)
    base: list[str] = []
    for part in unicodedata.normalize("NFKD", char):
        if part <= _LATIN1_LAST:
            base.append(part)
        elif not unicodedata.combining(part):
            return "?"
    return "".join(base) or "?"


# ── PDF Builder ───────────────────────────────────────────────


class AuditPDF(FPDF):
    """Custom PDF class with ActualPrice branding."""

    def __init__(self):
        super().__init__()
        self.set_auto_page_break(auto=True, margin=25)

    def normalize_text(self, text: str) -> str:
        """fpdf2 routes every cell/multi_cell/text/write call through here."""
        return super().normalize_text(_to_core_font_text(text))

    def header(self):
        # Brand bar
        self.set_fill_color(30, 64, 175)  # blue-700
        self.rect(0, 0, 210, 12, "F")
        self.set_font("Helvetica", "B", 8)
        self.set_text_color(255, 255, 255)
        self.set_xy(10, 3)
        self.cell(0, 6, "ActualPrice  |  Pricing Intelligence Report", ln=True)
        self.set_text_color(0, 0, 0)
        self.ln(6)

    def footer(self):
        self.set_y(-15)
        self.set_font("Helvetica", "I", 7)
        self.set_text_color(150, 150, 150)
        self.cell(
            0, 10, f"Generated {datetime.now(UTC).strftime('%B %d, %Y')}  |  Page {self.page_no()}/{{nb}}", align="C"
        )

    def section_title(self, title: str):
        self.set_font("Helvetica", "B", 14)
        self.set_text_color(30, 64, 175)
        self.cell(0, 10, title, ln=True)
        self.set_draw_color(30, 64, 175)
        self.line(10, self.get_y(), 200, self.get_y())
        self.ln(4)
        self.set_text_color(0, 0, 0)

    def fit_text(self, text: str, width: float, suffix: str = "...") -> str:
        """Return `text` on one line, trimmed (in the current font) to a cell `width` mm wide."""
        available = width - 2 * self.c_margin
        # Make the name drawable a piece at a time and stop at the first piece with which
        # it no longer fits. The costly part, mapping characters the font cannot draw, is
        # then bounded by what the cell can hold, not by the length of the name; past the
        # cell only the linear steps (normalising, the replacement table) see the name.
        # A name made mostly of characters that draw nothing never fills the cell and is
        # read to its end, but dropping such a character costs a comparison or a lookup.
        drawable = ""
        line = ""
        for piece in _core_font_pieces(text):
            drawable += piece
            line = " ".join(drawable.split())
            if self.get_string_width(line) > available:
                break
        else:
            return line  # the whole name, and it fits
        # One pass over what was kept, stopping at the first character that no longer fits.
        budget = available - self.get_string_width(suffix)
        used = 0.0
        kept = 0
        for char in line:
            used += self.get_string_width(char)
            if used > budget:
                break
            kept += 1
        return line[:kept].rstrip() + suffix

    def metric_box(self, label: str, value: str, color_rgb: tuple = (220, 38, 38)):
        """Draw a highlighted metric."""
        self.get_x()
        self.get_y()
        self.set_font("Helvetica", "", 9)
        self.set_text_color(100, 100, 100)
        self.cell(60, 5, label, ln=True)
        self.set_font("Helvetica", "B", 20)
        self.set_text_color(*color_rgb)
        self.cell(60, 10, value, ln=True)
        self.set_text_color(0, 0, 0)
        self.ln(2)


def generate_audit_pdf(audit: RetrospectiveAuditResponse) -> bytes:
    """
    Generate a PDF from a RetrospectiveAuditResponse.

    Returns raw PDF bytes ready for HTTP response or file save.
    """
    pdf = AuditPDF()
    pdf.alias_nb_pages()
    pdf.add_page()

    summary = audit.summary

    def money(amount: Decimal, currency: str | None = summary.currency) -> str:
        return amount_text(amount, currency, decimals=0)

    # ── Title ─────────────────────────────────────────────
    pdf.set_font("Helvetica", "B", 22)
    pdf.set_text_color(17, 24, 39)
    pdf.cell(0, 12, "Retrospective Pricing Audit", ln=True)

    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(107, 114, 128)
    period = f"{_fmt_date(summary.analysis_period_start)} - {_fmt_date(summary.analysis_period_end)}"
    pdf.cell(
        0,
        6,
        f"{summary.lookback_days}-day analysis  |  {summary.total_products_analyzed} products  |  {period}",
        ln=True,
    )
    pdf.ln(8)

    # ── Headline: Total Impact ────────────────────────────
    pdf.section_title("Money Left on the Table")

    # Big red number
    pdf.set_font("Helvetica", "B", 36)
    pdf.set_text_color(220, 38, 38)
    pdf.cell(0, 18, money(summary.total_estimated_impact), ln=True)
    pdf.set_font("Helvetica", "", 11)
    pdf.set_text_color(107, 114, 128)
    assumed = f"assuming {summary.assumed_daily_units} sales a day of each product"
    pdf.cell(0, 6, f"Estimated pricing gap over {summary.lookback_days} days, {assumed}", ln=True)
    if others := summary.products_in_other_currencies:
        pdf.cell(0, 6, f"Products sold in another currency, not counted: {others}", ln=True)
    pdf.ln(6)

    # Breakdown row
    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(220, 38, 38)
    pdf.cell(63, 6, f"Lost Revenue: {money(summary.total_lost_revenue)}")
    pdf.set_text_color(234, 88, 12)
    pdf.cell(63, 6, f"Missed Margin: {money(summary.total_missed_margin)}")
    pdf.set_text_color(107, 114, 128)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(63, 6, f"Avg overpriced: {_fmt_pct(summary.avg_overpriced_gap_percent)}", ln=True)
    pdf.ln(4)

    # Projections box
    pdf.set_fill_color(254, 242, 242)  # red-50
    pdf.set_draw_color(252, 165, 165)  # red-300
    pdf.rect(10, pdf.get_y(), 190, 18, "DF")
    y_box = pdf.get_y() + 3
    pdf.set_xy(15, y_box)
    pdf.set_font("Helvetica", "B", 11)
    pdf.set_text_color(153, 27, 27)
    pdf.cell(90, 5, f"Monthly projection: {money(summary.monthly_projected_loss)}/mo")
    pdf.cell(90, 5, f"Annual projection: {money(summary.annual_projected_loss)}/yr", ln=True)
    pdf.set_xy(15, y_box + 8)
    pdf.set_font("Helvetica", "", 9)
    pdf.set_text_color(107, 114, 128)
    pdf.cell(0, 5, "At current pricing patterns, this is what you stand to lose going forward.", ln=True)
    pdf.ln(12)

    # ── Per-SKU Table ─────────────────────────────────────
    pdf.section_title("Product-by-Product Breakdown")

    # Sort by impact
    skus: list[SKUAuditResult] = sorted(
        audit.sku_results,
        key=lambda s: float(s.total_estimated_impact),
        reverse=True,
    )

    # Table header
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_fill_color(243, 244, 246)  # gray-100
    pdf.set_text_color(75, 85, 99)
    col_widths = [52, 22, 28, 20, 22, 22, 24]
    headers = ["Product", "Your Price", "Comp. Avg", "Gap", "Over/Under", "Aligned", "Est. Impact"]
    for i, h in enumerate(headers):
        pdf.cell(col_widths[i], 7, h, border=1, fill=True, align="C" if i > 0 else "L")
    pdf.ln()

    # Table rows
    pdf.set_font("Helvetica", "", 8)
    pdf.set_text_color(31, 41, 55)
    for sku in skus:
        # Trim long names to the column. Sanitise first: one character can map to
        # several ("™" -> "(TM)"), so trimming the raw name could still overflow.
        name = pdf.fit_text(sku.product_name, col_widths[0])

        impact = float(sku.total_estimated_impact)
        if impact > 500:
            pdf.set_fill_color(254, 242, 242)  # red tint for high impact
            fill = True
        else:
            fill = False

        pdf.cell(col_widths[0], 6, name, border=1, fill=fill)
        pdf.cell(col_widths[1], 6, money(sku.current_price, sku.currency), border=1, align="R", fill=fill)
        pdf.cell(
            col_widths[2],
            6,
            money(sku.current_competitor_avg, sku.currency) if sku.current_competitor_avg else "-",
            border=1,
            align="R",
            fill=fill,
        )
        pdf.cell(col_widths[3], 6, _fmt_pct(sku.current_gap_percent), border=1, align="R", fill=fill)
        pdf.cell(col_widths[4], 6, f"{sku.days_overpriced}d / {sku.days_underpriced}d", border=1, align="C", fill=fill)
        pdf.cell(col_widths[5], 6, f"{sku.days_aligned}d", border=1, align="C", fill=fill)

        # Impact in red if significant
        pdf.set_text_color(220, 38, 38) if impact > 100 else pdf.set_text_color(31, 41, 55)
        pdf.cell(col_widths[6], 6, money(sku.total_estimated_impact, sku.currency), border=1, align="R", fill=fill)
        pdf.set_text_color(31, 41, 55)
        pdf.ln()

        # Page break safety
        if pdf.get_y() > 260:
            pdf.add_page()

    pdf.ln(8)

    # ── Top Offenders Callout ─────────────────────────────
    if summary.top_loss_products:
        pdf.set_fill_color(255, 251, 235)  # amber-50
        pdf.set_draw_color(251, 191, 36)  # amber-400
        box_h = 14 + len(summary.top_loss_products) * 5
        pdf.rect(10, pdf.get_y(), 190, box_h, "DF")
        pdf.set_xy(15, pdf.get_y() + 3)
        pdf.set_font("Helvetica", "B", 10)
        pdf.set_text_color(146, 64, 14)
        pdf.cell(0, 5, "Highest Impact Products:", ln=True)
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(107, 114, 128)
        for i, name in enumerate(summary.top_loss_products[:5], 1):
            pdf.set_x(20)
            pdf.cell(0, 5, pdf.fit_text(f"{i}. {name}", 175), ln=True)
        pdf.ln(6)

    # ── CTA Section ───────────────────────────────────────
    if pdf.get_y() > 240:
        pdf.add_page()

    pdf.ln(8)
    pdf.set_fill_color(30, 64, 175)  # blue-700
    pdf.rect(10, pdf.get_y(), 190, 30, "F")
    y_cta = pdf.get_y() + 5
    pdf.set_xy(15, y_cta)
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(255, 255, 255)
    pdf.cell(0, 8, "Stop leaving money on the table.", ln=True)
    pdf.set_x(15)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 5, "ActualPrice checks your competitors' prices once a day and shows where to adjust yours.", ln=True)
    pdf.set_x(15)
    pdf.set_font("Helvetica", "B", 10)
    pdf.cell(0, 6, "Book a demo: https://cal.com/actualprice/demo", ln=True)
    pdf.ln(10)

    # ── Methodology ───────────────────────────────────────
    pdf.set_text_color(0, 0, 0)
    pdf.set_font("Helvetica", "I", 7)
    pdf.set_text_color(156, 163, 175)
    pdf.multi_cell(190, 4, audit.methodology)

    # fpdf2 returns a bytearray. Starlette's Response only accepts bytes/memoryview
    # (it calls .encode() on anything else), so hand back real bytes as annotated.
    return bytes(pdf.output())
