"""Spreadsheet extraction: the table plus a checked column mapping, built into lines by code.

SPEC F2 (M1 PR 5). No `extract_po` call: the only model call is `map_columns` (plus at most
one retry), which returns references; every value below is copied from a cell or
normalized from it (`values.py`), so nothing is invented and a cell can't make the model
write a value that isn't in some cell.

- Lines: every table row from `first_data_row` on, except the footer rows the mapping
  names (totals, subtotals: Q-PR5-6). Skipped rows with data are never dropped
  silently: a `rows_skipped` warning lists the numbers and text of every footer row and
  every non-empty row above `first_data_row`, except rows a header reference uses and
  the heading row directly above (owner, M4; `_skipped_rows`). `raw_text` is the
  row's non-empty cells joined with " | ". A row with no value in any mapped column is a
  `comment` line, otherwise a `product` line. Unmapped fields are null (never guessed).
- Text fields are the cell text without surrounding whitespace. Numbers, line numbers and
  dates that don't normalize are null with an `unparsed_value` warning (Q-PR5-2); a
  negative qty, price or total is kept, with a `negative_value` warning (owner,
  2026-11-16).
- Line confidence is the mapping's confidence, capped at 0.5 when the line has an
  `unparsed_value` (Q-PR5-6). `header_confidence` is the mapping's confidence.
- Header facts are the exact substrings the mapping pointed to (checked); dates are
  parsed by code and keep their raw text; `currency` is an ISO code or null. Addresses
  are `raw_text` only (the referenced cells, one per line; Q-PR5-3). A header value must
  be whole tokens of its cell (`check_mapping`), and `ExtractionResult.sources` keeps the
  cell (row, column) behind each header fact and address line (`sec` M5).
- The result is validated against `po_extraction.v1` and checked like `extract_po`'s
  (`checks.run_checks`), against the table's text: grounding is a self-check. Failure
  paths are as for `extract_po`; logs carry codes and counts only.
"""

import re
from decimal import Decimal
from typing import Any, Final

import structlog
from pydantic import ValidationError

from app.extraction.checks import run_checks
from app.extraction.column_mapping import (
    TABLE_DELIMITERS,
    ColumnMapping,
    TableIndex,
    column_letter,
    map_columns,
)
from app.extraction.extract import (
    ExtractionResult,
    ExtractionSettings,
    ValueSource,
    injection_markers,
)
from app.extraction.grounding import ExtractionWarning, WarningDetails
from app.extraction.inputs.errors import InputWarningCode
from app.extraction.inputs.table import SheetTable, TableRow
from app.extraction.schema import SCHEMA_VERSION, PurchaseOrderExtraction
from app.extraction.values import to_decimal, to_iso_date, to_line_no
from app.llm.client import LLMClient

log = structlog.get_logger("app.extraction")

CELL_SEPARATOR: Final = " | "
LINES_PATH: Final = "lines"
UNPARSED_CONFIDENCE_CAP: Final = 0.5
_TEXT_LINE_FIELDS: Final = frozenset(
    {"customer_part_number", "vendor_part_number", "description", "uom"}
)
_NUMBER_LINE_FIELDS: Final = frozenset({"qty", "unit_price", "extended_price"})
_TEXT_HEADER_FIELDS: Final = frozenset(
    {"customer_name", "customer_po_number", "payment_terms", "notes"}
)
_DATE_HEADER_FIELDS: Final = frozenset({"po_date", "requested_ship_date"})
_CURRENCY_RE: Final = re.compile(r"[A-Z]{3}")
_HEADER_FIELDS: Final = (
    "customer_name",
    "customer_po_number",
    "po_date_raw",
    "po_date",
    "requested_ship_date_raw",
    "requested_ship_date",
    "ship_to",
    "bill_to",
    "order_total",
    "currency",
    "payment_terms",
    "notes",
)
_LINE_FIELDS: Final = (
    "line_no",
    "customer_part_number",
    "vendor_part_number",
    "description",
    "qty",
    "uom",
    "unit_price",
    # Always None: column_mapping.v1 has no price_per field (M1-SHEET-PRICE-PER).
    "price_per",
    "extended_price",
)


class _Builder:
    def __init__(self) -> None:
        self.warnings: list[ExtractionWarning] = []
        self.skipped: tuple[TableRow, ...] = ()

    def flag(self, code: Any, path: str) -> None:
        self.warnings.append(ExtractionWarning(code=code, path=path))

    def number(self, text: str, path: str) -> Decimal | None:
        value = to_decimal(text)
        if value is None:
            self.flag("unparsed_value", path)
        elif value < 0:
            self.flag("negative_value", path)
        return value


def source_text(table: SheetTable) -> str:
    """The table as text: each row's non-empty cells joined (the lines' `raw_text`)."""
    return "\n".join(
        CELL_SEPARATOR.join(cell for cell in row.cells if cell is not None) for row in table.rows
    )


def _header(mapping: ColumnMapping, index: TableIndex, builder: _Builder) -> dict[str, Any]:
    header: dict[str, Any] = dict.fromkeys(_HEADER_FIELDS)
    for fact in mapping.header_values:
        value = fact.value.strip()
        path = f"header.{fact.field}"
        if fact.field in _TEXT_HEADER_FIELDS:
            header[fact.field] = value
        elif fact.field in _DATE_HEADER_FIELDS:
            header[f"{fact.field}_raw"] = value
            header[fact.field] = to_iso_date(value)
            if header[fact.field] is None:
                builder.flag("unparsed_value", path)
        elif fact.field == "order_total":
            header["order_total"] = builder.number(value, path)
        else:  # currency: an ISO code as printed (any case), never a symbol
            if _CURRENCY_RE.fullmatch(value.upper()):
                header["currency"] = value.upper()
            else:
                builder.flag("unparsed_value", path)
    for address in mapping.addresses:
        cells = [index.cell(ref.row, ref.column) for ref in address.cells]
        header[address.field] = {
            "raw_text": "\n".join(cell for cell in cells if cell is not None),
            **dict.fromkeys(
                ("name", "attention", "line1", "line2", "city", "state", "postal_code", "country")
            ),
        }
    return header


_NUMERIC_LINE_FIELDS: Final = ("line_no", "qty", "unit_price", "extended_price")


def _skipped_rows(
    mapping: ColumnMapping, table: SheetTable, positions: dict[str, int]
) -> tuple[TableRow, ...]:
    """Rows with data that are not lines: none disappears silently (owner, M4).

    Every non-empty row above `first_data_row`, and every footer row, is skipped and
    listed, except:
    - rows whose every non-empty cell a `header_values` or `addresses` reference uses
      (their content is in the header, with its source cell); a row with one more,
      unreferenced cell is listed (`sec` L-c);
    - the single heading row: the row directly above `first_data_row`, if it holds text
      in a mapped column and no number in a mapped numeric column; with no numeric
      column mapped, only if every non-empty cell in it is non-numeric text.
    """
    first = mapping.first_data_row
    if first is None:
        return ()
    numeric = [positions[name] for name in _NUMERIC_LINE_FIELDS if name in positions]
    mapped = list(positions.values())
    # Cells (row, column letter) a header reference reads.
    used = {(fact.row, fact.column) for fact in mapping.header_values}
    used |= {(ref.row, ref.column) for address in mapping.addresses for ref in address.cells}
    letters = [column_letter(column) for column in table.columns]

    def fully_used(row: TableRow) -> bool:
        """Every non-empty cell is referenced: a partly used row still lists (`sec` L-c)."""
        return all(
            cell is None or (row.number, letter) in used
            for cell, letter in zip(row.cells, letters, strict=True)
        )

    footers = set(mapping.footer_rows)

    def is_number(cell: str | None) -> bool:
        return cell is not None and to_decimal(cell) is not None

    def is_heading(row: TableRow) -> bool:
        if not any(row.cells[p] is not None for p in mapped):
            return False
        if numeric:
            return not any(is_number(row.cells[p]) for p in numeric)
        return not any(is_number(cell) for cell in row.cells)

    above = [row for row in table.rows if row.number < first]
    heading = above[-1].number if above and is_heading(above[-1]) else None
    skipped = [row for row in above if not fully_used(row) and row.number != heading]
    skipped += [row for row in table.rows if row.number >= first and row.number in footers]
    return tuple(sorted(skipped, key=lambda row: row.number))


def _row_text(row: TableRow) -> str:
    return CELL_SEPARATOR.join(cell for cell in row.cells if cell is not None)


def _lines(
    mapping: ColumnMapping, table: SheetTable, index: TableIndex, builder: _Builder
) -> list[dict[str, Any]]:
    first = mapping.first_data_row
    if mapping.document_type != "purchase_order" or first is None:
        return []
    footers = set(mapping.footer_rows)
    positions: dict[str, int] = {}
    for assignment in mapping.columns:
        position = index.column_index(assignment.column)
        if position is not None:
            positions[assignment.field] = position
    builder.skipped = _skipped_rows(mapping, table, positions)
    lines: list[dict[str, Any]] = []
    for row in table.rows:
        if row.number < first or row.number in footers:
            continue
        number = len(lines)
        line: dict[str, Any] = dict.fromkeys(_LINE_FIELDS)
        mapped = False
        unparsed = False
        for name, position in positions.items():
            cell = row.cells[position]
            if cell is None:
                continue
            mapped = True
            text = cell.strip()
            path = f"lines.{number}.{name}"
            before = len(builder.warnings)
            if name in _TEXT_LINE_FIELDS:
                line[name] = text
            elif name == "line_no":
                line[name] = to_line_no(text)
                if line[name] is None:
                    builder.flag("unparsed_value", path)
            else:
                line[name] = builder.number(text, path)
            unparsed = unparsed or any(
                w.code == "unparsed_value" for w in builder.warnings[before:]
            )
        line["raw_text"] = _row_text(row)
        line["line_type"] = "product" if mapped else "comment"
        line["page"] = None
        line["confidence"] = (
            min(mapping.confidence, UNPARSED_CONFIDENCE_CAP) if unparsed else mapping.confidence
        )
        lines.append(line)
    return lines


def value_sources(mapping: ColumnMapping) -> tuple[ValueSource, ...]:
    """The cell behind each header fact and each address line (`sec` M5)."""
    facts = [
        ValueSource(path=f"header.{fact.field}", row=fact.row, column=fact.column)
        for fact in mapping.header_values
    ]
    cells = [
        ValueSource(path=f"header.{address.field}", row=ref.row, column=ref.column)
        for address in mapping.addresses
        for ref in address.cells
    ]
    return (*facts, *cells)


def build_extraction(
    mapping: ColumnMapping, table: SheetTable
) -> tuple[PurchaseOrderExtraction, tuple[ExtractionWarning, ...]]:
    """Raises `ValidationError` only on a bug: every value is checked before."""
    index = TableIndex(table)
    builder = _Builder()
    header = _header(mapping, index, builder)
    lines = _lines(mapping, table, index, builder)
    extraction = PurchaseOrderExtraction.model_validate(
        {
            "schema_version": SCHEMA_VERSION,
            "document_type": mapping.document_type,
            "header": header,
            "header_confidence": mapping.confidence,
            "lines": lines,
        }
    )
    skipped: tuple[ExtractionWarning, ...] = ()
    if builder.skipped:
        skipped = (
            ExtractionWarning(
                code="rows_skipped",
                path=LINES_PATH,
                details=WarningDetails(
                    rows=tuple(row.number for row in builder.skipped),
                    texts=tuple(_row_text(row) for row in builder.skipped),
                ),
            ),
        )
    return extraction, skipped + tuple(builder.warnings)


TABLE_PATH: Final = "table"
# The mapping sample's own delimiter pattern (`<table` too): what the detector looks for.
TABLE_MARKERS: Final = injection_markers(TABLE_DELIMITERS)


def table_warnings(
    table: SheetTable, input_warnings: tuple[InputWarningCode, ...] = ()
) -> tuple[ExtractionWarning, ...]:
    """The parser's spreadsheet warnings, with their details (owner, plan item (a)).

    Sheet names are document content: they are shown to the reviewer from here, never
    logged and never sent to the model (the mapping sample never holds them).
    """
    warnings: list[ExtractionWarning] = []
    if table.other_sheets or "other_sheets_ignored" in input_warnings:
        warnings.append(
            ExtractionWarning(
                code="other_sheets_ignored",
                path=TABLE_PATH,
                details=WarningDetails(names=table.other_sheets),
            )
        )
    if table.hidden_rows or table.hidden_columns:
        warnings.append(
            ExtractionWarning(
                code="hidden_cells_ignored",
                path=TABLE_PATH,
                details=WarningDetails(
                    hidden_rows=table.hidden_rows, hidden_columns=table.hidden_columns
                ),
            )
        )
    if table.formulas_without_value:
        warnings.append(
            ExtractionWarning(
                code="formula_without_value",
                path=TABLE_PATH,
                details=WarningDetails(count=table.formulas_without_value),
            )
        )
    return tuple(warnings)


async def extract_spreadsheet(
    client: LLMClient,
    table: SheetTable,
    settings: ExtractionSettings,
    *,
    input_warnings: tuple[InputWarningCode, ...] = (),
) -> ExtractionResult:
    """`settings`: normally `column_mapping.mapping_settings(LLM_MAPPING_MODEL)`.
    `input_warnings`: the `ParsedDocument`'s, so a sheet warning without a usable name
    still shows."""
    run = await map_columns(client, table, settings)
    outcome, prompt = run.outcome, run.prompt

    def failed(code: Any) -> ExtractionResult:
        return ExtractionResult(
            status="failed",
            extraction=None,
            error_code=code,
            warnings=(),
            calls=outcome.calls,
            prompt_version=prompt.prompt_version,
            prompt_sha256=prompt.sha256,
            grounding_checked=False,
        )

    if outcome.failure is not None or outcome.parsed is None:
        return failed(outcome.failure or "schema_validation_failed")
    try:
        extraction, line_warnings = build_extraction(outcome.parsed, table)
        warnings = table_warnings(table, input_warnings) + line_warnings
    except (ValidationError, ValueError) as error:
        # Our own build broke the schema or a warning's bounds (`sec` L-a): a bug, never
        # the document's fault. The billed calls are kept; the log has the error count
        # or type only, never a value or a message.
        if isinstance(error, ValidationError):
            log.error("extraction.spreadsheet_build_failed", error_count=error.error_count())
        else:
            log.error("extraction.spreadsheet_build_failed", error_type=type(error).__name__)
        return failed("schema_validation_failed")
    # Grounding and line grounding are a self-check here: every value comes from a cell,
    # so they should never flag. Each check is crash-safe: the paid call is kept.
    # Building the text is guarded like a check (`sec` L4): a crash is "not verified"
    # plus `check_failed`, never the lost call.
    text: str | None = None
    unread: tuple[ExtractionWarning, ...] = ()
    try:
        text = source_text(table)
    except Exception as error:
        log.warning("extraction.check_failed", check="source_text", error_type=type(error).__name__)
        unread = (ExtractionWarning(code="check_failed", path="checks.source_text"),)
    checked, grounding_checked = run_checks(extraction, text, TABLE_MARKERS)
    warnings += checked + unread
    log.info(
        "extraction.spreadsheet_built",
        line_count=len(extraction.lines),
        skipped_rows=sum(len(w.details.rows) for w in warnings if w.details is not None),
        warning_count=len(warnings),
        document_type=extraction.document_type,
    )
    return ExtractionResult(
        status="extracted",
        extraction=extraction,
        error_code=None,
        warnings=warnings,
        calls=outcome.calls,
        prompt_version=prompt.prompt_version,
        prompt_sha256=prompt.sha256,
        grounding_checked=grounding_checked,
        sources=value_sources(outcome.parsed),
    )
