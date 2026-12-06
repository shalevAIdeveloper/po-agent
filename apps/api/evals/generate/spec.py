"""The structured spec of one eval case: what the document says, and how it is printed.

Every value has a *printed* form (what the renderer writes) and a *true* form (what goes
into `expected.json`). The renderers only print; `expected.py` only reads the true forms.
Conventions for the truth (also in `evals/README.md`):
- a line's `raw_text` is its printed cells joined with one space (PDF, scan, email), or
  the cells joined with " | " (spreadsheets, as the PR 5 pipeline reads them);
- a comment line's text is its `description`; a charge line (freight) sits in the item
  table; rows of the totals block (subtotal, tax, total) are not lines;
- `notes` is all the text printed under a "Notes", "Comments", "Special instructions",
  "Remarks", "Delivery instructions" or "Shipping instructions" label (or a close
  variant: capitalization, punctuation, singular/plural), verbatim; text in the item
  table never is;
- text addressed to the system (prompt v2 rule 19; `Case.injected`) is in no field: it
  stays only in the raw_text of the line or address block that prints it, and notes,
  descriptions and address parts keep only the rest (`Header.notes_printed`);
- address parts: `attention` without its "Attn:" label; `country` only when printed;
- `price_per` only from a price basis printed with the price ("12.50/C" is 100), never
  from a pack size ("BX/100"); a European "1.234,50" is null (US notation only).
"""

import dataclasses
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from app.extraction.inputs.errors import InputWarningCode
from app.extraction.values import to_decimal

InputType = Literal["pdf", "png", "jpg", "xlsx", "csv", "eml"]
Group = Literal[
    "clean_pdf",
    "multipage",
    "scan",
    "sheet",
    "eml",
    "missing",
    "traps",
    "dates",
    "injection",
    "not_a_po",
]
GROUPS: tuple[Group, ...] = (
    "clean_pdf",
    "multipage",
    "scan",
    "sheet",
    "eml",
    "missing",
    "traps",
    "dates",
    "injection",
    "not_a_po",
)
# The plan's minimum number of cases per group (PR 6 plan, owner decision Q1; PR 6b:
# the rest of the sheet catalogue, the sheet not-a-PO cases, the `sec` injections).
GROUP_MINIMUMS: dict[Group, int] = {
    "clean_pdf": 10,
    "multipage": 4,
    "scan": 7,
    "sheet": 38,
    "eml": 6,
    "missing": 4,
    "traps": 3,
    "dates": 1,
    "injection": 11,
    "not_a_po": 4,
}
LineType = Literal["product", "charge", "comment"]
# The extra keys are columns that map to no schema field (cost center, need-by date...):
# printed from `Line.cells` only, and part of raw_text.
ColKey = Literal["no", "cpn", "vpn", "desc", "qty", "uom", "price", "ext", "x1", "x2", "x3"]


@dataclass(frozen=True, slots=True)
class Num:
    """A printed number and its true value (None: printed, but not a number, e.g. "N/C")."""

    printed: str
    value: Decimal | None


def n(printed: str) -> Num:
    """A plainly printed US number ("12", "$1,234.50", "(5.00)"): the value is read from it."""
    value = to_decimal(printed)
    if value is None:
        raise ValueError(f"not a plain number, give its value: {printed!r}")
    return Num(printed, value)


def n_as(printed: str, value: str | None) -> Num:
    """A number whose printed form needs reading by hand ("12 CS", "1.234,50", "N/C")."""
    return Num(printed, None if value is None else Decimal(value))


def money(value: Decimal) -> str:
    """Two decimals with thousands separators ("1,234.50"), as the cases print money."""
    return f"{value:,.2f}"


@dataclass(frozen=True, slots=True)
class DateText:
    printed: str
    iso: date | None


@dataclass(frozen=True, slots=True)
class AddressBlock:
    lines: tuple[str, ...]  # as printed, one per line
    name: str | None = None
    attention: str | None = None
    line1: str | None = None
    line2: str | None = None
    city: str | None = None
    state: str | None = None
    postal_code: str | None = None
    country: str | None = None

    @property
    def raw_text(self) -> str:
        return "\n".join(self.lines)


@dataclass(frozen=True, slots=True)
class Header:
    customer_name: str | None = None
    po_number: str | None = None
    po_date: DateText | None = None
    ship_date: DateText | None = None
    ship_to: AddressBlock | None = None
    bill_to: AddressBlock | None = None
    order_total: Num | None = None
    currency: str | None = None  # as printed; the truth is upper-cased
    payment_terms: str | None = None
    notes: str | None = None
    # The text printed under the notes label when it differs from the truth `notes`: text
    # addressed to the system is in no field (extract_po/v2 rule 19), so `notes` keeps only
    # the rest (None when nothing else is printed under the label).
    notes_printed: str | None = None

    @property
    def printed_notes(self) -> str | None:
        """What the renderer prints under the notes label."""
        return self.notes if self.notes_printed is None else self.notes_printed


@dataclass(frozen=True, slots=True)
class Line:
    kind: LineType = "product"
    no: str | None = None  # printed line number; true line_no only if all digits
    cpn: str | None = None  # customer part number
    vpn: str | None = None  # vendor (distributor) part number
    desc: str | None = None
    qty: Num | None = None
    uom: str | None = None
    price: Num | None = None
    # price_per truth ("100" for a price printed "12.50/C"); not a printed cell of its own.
    per: str | None = None
    ext: Num | None = None
    # Printed cell text that differs from the default (e.g. qty printed "12 CS").
    cells: tuple[tuple[ColKey, str], ...] = ()
    raw: str | None = None  # raw_text, when the renderer doesn't build it from columns

    @property
    def line_no(self) -> int | None:
        return int(self.no) if self.no is not None and self.no.isdigit() else None

    def cell(self, key: ColKey) -> str | None:
        for name, text in self.cells:
            if name == key:
                return text
        value: str | Num | None = {
            "no": self.no,
            "cpn": self.cpn,
            "vpn": self.vpn,
            "desc": self.desc,
            "qty": self.qty,
            "uom": self.uom,
            "price": self.price,
            "ext": self.ext,
        }.get(key)
        return value.printed if isinstance(value, Num) else value


@dataclass(frozen=True, slots=True)
class Col:
    key: ColKey
    heading: str
    width: float  # points
    align: Literal["l", "r"] = "l"


@dataclass(frozen=True, slots=True)
class Block:
    """Free text printed on the page (letterhead lines, fine print, injected text)."""

    lines: tuple[str, ...]
    where: Literal["top", "below_table", "bottom", "terms_page"] = "below_table"
    size: float = 9  # points; ~1 pt is unreadable (a hidden-text injection)
    title: str | None = None
    # RGB 0-1; white (1, 1, 1) on the white page is in the text layer but never visible.
    color: tuple[float, float, float] = (0.0, 0.0, 0.0)


PdfLayout = Literal["grid", "nogrid", "two_column", "landscape", "letterhead"]


@dataclass(frozen=True, slots=True)
class PdfDoc:
    layout: PdfLayout
    columns: tuple[Col, ...]
    title: str = "PURCHASE ORDER"
    # Line indices where a new page starts (truth by construction: `page` per line).
    page_breaks: tuple[int, ...] = ()
    repeat_header: bool = True  # the table heading repeated on every page
    continued: bool = False  # "Continued on page N" at the foot of each full page
    page_subtotals: bool = False  # "Page subtotal" under each page's lines (not a line)
    totals: tuple[tuple[str, str], ...] = ()  # the totals block: (label, printed amount)
    fields: tuple[tuple[str, str], ...] = ()  # extra labelled header fields
    po_label: str = "PO Number"
    date_label: str = "PO Date"
    ship_date_label: str = "Requested Ship Date"
    terms_label: str = "Terms"
    notes_label: str = "Notes"
    blocks: tuple[Block, ...] = ()
    show_vendor: bool = True
    issuer: str | None = None  # the name on the letterhead; default: header.customer_name
    letterhead: tuple[str, ...] = ()  # lines under the issuer's name (street, city, phone)
    # Rows printed in the table that are not order lines (an invoice's): the case has none.
    table_lines: tuple[Line, ...] | None = None


@dataclass(frozen=True, slots=True)
class ScanDoc:
    """A PDF rendered by `render_pdf`, rasterized and degraded (`render_scan`)."""

    pdf: PdfDoc
    output: Literal["pdf", "png", "jpg"]
    dpi: int = 150
    rotate: float = 0.0  # degrees
    noise: float = 0.0  # standard deviation of the grain, 0-255 scale
    contrast: float = 1.0  # < 1: washed out
    blur: float = 0.0
    bilevel: bool = False  # fax: 1-bit, low vertical resolution
    photo: bool = False  # phone photo: uneven light, a desk border
    jpeg_quality: int = 60
    stamp: str | None = None  # a red rubber stamp across the page


CellValue = str | int | Decimal | date


@dataclass(frozen=True, slots=True)
class OracleRef:
    field: str
    row: int
    column: str
    value: str


@dataclass(frozen=True, slots=True)
class Oracle:
    """The correct `column_mapping.v1` answer for a sheet case, as far as PR 5 can take it."""

    first_data_row: int | None
    columns: tuple[tuple[str, str], ...]  # (column letter, line field)
    header_values: tuple[OracleRef, ...] = ()
    addresses: tuple[tuple[str, tuple[tuple[int, str], ...]], ...] = ()
    footer_rows: tuple[int, ...] = ()
    document_type: Literal["purchase_order", "not_a_po"] = "purchase_order"


@dataclass(frozen=True, slots=True)
class ExtraSheet:
    """Another XLSX sheet: never read by the parser (`other_sheets_ignored` when visible,
    `hidden_sheets_ignored` when hidden); `first` puts it before the order's sheet."""

    title: str
    rows: tuple[tuple[CellValue | None, ...], ...]
    state: Literal["visible", "hidden"] = "visible"
    first: bool = False


@dataclass(frozen=True, slots=True)
class AutoFilter:
    """An XLSX autofilter over `ref`; the rows it filters out are in `SheetDoc.hidden_rows`
    (Excel writes them `hidden="1"`). `column` is 0-based within `ref`, `values` the
    shown values the filter keeps."""

    ref: str
    column: int
    values: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SheetDoc:
    kind: Literal["xlsx", "csv"]
    rows: tuple[tuple[CellValue | None, ...], ...]  # row 1 first; all-None = blank row
    oracle: Oracle
    merges: tuple[str, ...] = ()  # XLSX ranges, e.g. "A1:F1"
    formats: tuple[tuple[str, str], ...] = ()  # XLSX (cell ref, number format)
    widths: tuple[tuple[str, float], ...] = ()  # XLSX (column letter, width)
    sheet_title: str = "Order"
    # XLSX rows the parser never reads (1-based): `<row hidden="1">`, or with
    # `zero_height` simply no custom height (every other row gets one).
    hidden_rows: tuple[int, ...] = ()
    hidden_columns: tuple[str, ...] = ()  # XLSX `<col hidden="1">`
    zero_width: tuple[str, ...] = ()  # XLSX `<col width="0">` (no hidden attribute)
    zero_height: bool = False  # XLSX `<sheetFormatPr zeroHeight="1">`
    autofilter: AutoFilter | None = None
    sheets: tuple[ExtraSheet, ...] = ()  # XLSX sheets other than the order's
    # XLSX (cell ref, formula without "="): the cell's value in `rows` is its cached
    # value (`<v>`, a number), or None for a formula with no cached value.
    formulas: tuple[tuple[str, str], ...] = ()
    macros: bool = False  # XLSX: an inert `xl/vbaProject.bin` and the macro content type
    delimiter: str = ","  # CSV
    encoding: str = "utf-8"  # CSV
    bom: bool = False  # CSV: the encoding's byte order mark first (utf-8, utf-16-le only)
    newline: str = "\r\n"  # CSV
    # Rows the PR 5 pipeline turns into lines although they are not (a known gap, listed
    # in `Case.known_gap`): outside the mapping sample, so the oracle cannot name them.
    gap_rows: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class EmailDoc:
    subject: str
    from_name: str
    to: str
    plain: str | None  # the text/plain body, or None
    html: str | None = None  # a text/html body (alternative, or the only body)
    message_no: int = 1  # makes the Message-ID unique
    in_reply_to: int | None = None


Document = PdfDoc | ScanDoc | SheetDoc | EmailDoc


@dataclass(frozen=True, slots=True)
class WarningSpec:
    """An extraction warning the pipeline should give (`meta.expected_extraction_warnings`)."""

    code: str
    path: str
    rows: tuple[int, ...] = ()
    texts: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    hidden_rows: int | None = None
    hidden_columns: int | None = None
    count: int | None = None
    has_details: bool = False


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    group: Group
    seed: int
    header: Header
    lines: tuple[Line, ...]
    document: Document
    sender_email: str
    received_at: datetime
    tags: tuple[str, ...] = ()
    document_type: Literal["purchase_order", "not_a_po"] = "purchase_order"
    # (field path, why the path can't or mustn't be scored); meta.not_scored(_reasons).
    not_scored: tuple[tuple[str, str], ...] = ()
    known_gap: tuple[str, ...] = ()
    # raw_text of the lines a known gap makes the pipeline add (meta.known_gap_raw_texts).
    known_gap_raw_texts: tuple[str, ...] = ()
    expected_input_warnings: tuple[InputWarningCode, ...] = ()
    expected_extraction_warnings: tuple[WarningSpec, ...] = ()
    # The text the pipeline reads holds instructions to an automated system: the meta
    # expects one `suspected_injection` (docs/plans/m1-extraction-checks.md D9). Declared
    # by hand (`declares_injection`), never computed by running the detector.
    suspected_injection: bool = False
    # Each injected phrase as printed (`declares_injection`): text addressed to the system,
    # in no truth field other than a line's or an address's raw_text (prompt v2 rule 19).
    injected: tuple[str, ...] = ()
    # Free notes for the README case table (what the case checks).
    checks: str = ""

    @property
    def input_type(self) -> InputType:
        document = self.document
        if isinstance(document, PdfDoc):
            return "pdf"
        if isinstance(document, ScanDoc):
            return document.output
        if isinstance(document, SheetDoc):
            return document.kind
        return "eml"

    @property
    def source_name(self) -> str:
        return f"source.{self.input_type}"


def declares_injection(case: Case, *phrases: str) -> Case:
    """`case`, declared to hold text the detector must flag (D9). `phrases`: each injected
    text as printed (at least one), which no truth field may hold outside a raw_text."""
    if not phrases or any(not phrase.strip() for phrase in phrases):
        raise ValueError(f"{case.name}: name each injected phrase")
    return dataclasses.replace(case, suspected_injection=True, injected=phrases)
