"""XLSX with openpyxl (then repacked deterministically) and CSV as explicit bytes.

- XLSX: openpyxl writes the workbook; the package is then rewritten with entries sorted
  by name, a fixed ZipInfo (date, system, permissions) and the core properties' created
  and modified times fixed (openpyxl stamps them with the clock). Committed files are
  compared by ZIP entries (owner decision Q2), so the platform's zlib doesn't matter.
  Hidden rows and columns, autofilters, `zeroHeight` and extra sheets (also a hidden
  first sheet) are openpyxl's own; a zero column width is patched into the sheet XML
  (openpyxl leaves `width="0"` out), as are a formula's cached value (openpyxl writes
  formulas with an empty `<v />`) and, for an `.xlsm`, an inert `xl/vbaProject.bin`
  with the macro content type and relationship (the file stays `source.xlsx`: the
  type is read from the bytes). `visible_grid` is what the parser should read.
- CSV: Python's csv writer with the case's delimiter and line ending, encoded with the
  case's encoding, with its byte order mark if the case asks (UTF-8, UTF-16 LE: the
  mark is written explicitly, never the platform's byte order).

`shown(value)` is the text the PR 5 parser reads for a cell, used for `raw_text` and
the oracle's header values; the fixture tests check it against the parsed table.
"""

import codecs
import csv
import io
import re
import zipfile
from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from typing import Any, Final

import openpyxl
from openpyxl.utils import column_index_from_string, get_column_letter

from evals.generate.spec import CellValue, ExtraSheet, SheetDoc

FIXED_TIME: Final = "2026-11-01T00:00:00Z"
# openpyxl writes no width for 0: this unlikely width is written, then patched to "0".
ZERO_WIDTH_MARKER: Final = 0.123
ROW_HEIGHT: Final = 15.0  # the custom height of visible rows under `zeroHeight`
CONTENT_TYPES: Final = "[Content_Types].xml"
WORKBOOK_RELS: Final = "xl/_rels/workbook.xml.rels"
VBA_PART: Final = "xl/vbaProject.bin"
XLSX_WORKBOOK_TYPE: Final = (
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"
)
XLSM_WORKBOOK_TYPE: Final = "application/vnd.ms-excel.sheet.macroEnabled.main+xml"
VBA_TYPE: Final = "application/vnd.ms-office.vbaProject"
VBA_RELATIONSHIP: Final = "http://schemas.microsoft.com/office/2006/relationships/vbaProject"
# Not a VBA project (not even a CFB file): bytes that can never run as a macro.
INERT_VBA: Final = b"evals.generate: an inert placeholder, not a VBA project."
_BOMS: Final = {"utf-8": codecs.BOM_UTF8, "utf-16-le": codecs.BOM_UTF16_LE}
_ZIP_TIME: Final = (2026, 11, 1, 0, 0, 0)
_CORE_TIME_RE: Final = re.compile(
    r"(<dcterms:(?:created|modified)[^>]*>)[^<]*(</dcterms:(?:created|modified)>)"
)


def shown(value: CellValue, kind: str) -> str:
    """The cell's text as the parser renders it (XLSX numbers lose trailing zeros)."""
    if isinstance(value, str):
        return value
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, int) or kind == "csv":
        return str(value)
    number = float(value)
    if number == 0:
        return "0"
    return format(Decimal(f"{number:.15g}"), "f")


def _xlsx_value(value: CellValue) -> object:
    return float(value) if isinstance(value, Decimal) else value


def _repack(data: bytes, doc: SheetDoc | None = None, order_part: str = "") -> bytes:
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(data)) as source,
        zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target,
    ):
        entries = {name: source.read(name) for name in source.namelist()}
        if doc is not None:
            entries = _patch(entries, doc, order_part)
        for name in sorted(entries):
            payload = entries[name]
            if name == "docProps/core.xml":
                payload = _CORE_TIME_RE.sub(rf"\g<1>{FIXED_TIME}\g<2>", payload.decode()).encode()
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o644 << 16
            target.writestr(info, payload)
    return out.getvalue()


def _fill(sheet: Any, rows: Sequence[Sequence[CellValue | None]]) -> None:
    for row_number, row in enumerate(rows, start=1):
        for column, value in enumerate(row, start=1):
            if value is not None:
                sheet.cell(row=row_number, column=column, value=_xlsx_value(value))


def _check_hidden(doc: SheetDoc) -> None:
    if doc.zero_height and not doc.hidden_rows:
        raise ValueError("zero_height hides the rows in hidden_rows: name at least one")
    if set(doc.hidden_columns) & set(doc.zero_width):
        raise ValueError("a column is either hidden or zero-width, not both")
    if any(not 1 <= row <= len(doc.rows) for row in doc.hidden_rows):
        raise ValueError("hidden_rows must be rows of the sheet")


def _order_sheet(doc: SheetDoc, sheet: Any) -> None:
    _check_hidden(doc)
    sheet.title = doc.sheet_title
    _fill(sheet, doc.rows)
    for ref, number_format in doc.formats:
        sheet[ref].number_format = number_format
    for letter, width in doc.widths:
        sheet.column_dimensions[letter].width = width
    for letter in doc.hidden_columns:
        sheet.column_dimensions[letter].hidden = True
    for letter in doc.zero_width:
        # openpyxl leaves a zero width out; a marker width is rewritten to "0" (`_patch`).
        sheet.column_dimensions[letter].width = ZERO_WIDTH_MARKER
    if doc.zero_height:
        # Rows without a custom height are hidden; every other row gets one.
        sheet.sheet_format.zeroHeight = True
        for number in range(1, len(doc.rows) + 1):
            if number not in doc.hidden_rows:
                sheet.row_dimensions[number].height = ROW_HEIGHT
    else:
        for number in doc.hidden_rows:
            sheet.row_dimensions[number].hidden = True
    if doc.autofilter is not None:
        sheet.auto_filter.ref = doc.autofilter.ref
        sheet.auto_filter.add_filter_column(doc.autofilter.column, list(doc.autofilter.values))
    for cells in doc.merges:
        sheet.merge_cells(cells)


def _patch(entries: dict[str, bytes], doc: SheetDoc, order_part: str) -> dict[str, bytes]:
    """What openpyxl can't write as the case needs, by hand: a zero column width, a
    formula's cached value, and the macro part of an `.xlsm`."""
    out = dict(entries)
    sheet = out[order_part].decode()
    sheet = sheet.replace(f'width="{ZERO_WIDTH_MARKER:g}"', 'width="0"')
    cached = {ref: _cached(doc, ref) for ref, _ in doc.formulas}
    for ref, value in cached.items():
        if value is None:
            continue
        pattern = re.compile(rf'(<c r="{ref}"[^>]*>)(<f>[^<]*</f>)<v ?/>')
        sheet, count = pattern.subn(rf"\g<1>\g<2><v>{value}</v>", sheet)
        if count != 1:
            raise ValueError(f"formula cell {ref} not found in the sheet XML")
    out[order_part] = sheet.encode()
    if doc.macros:
        types = out[CONTENT_TYPES].decode()
        types = types.replace(XLSX_WORKBOOK_TYPE, XLSM_WORKBOOK_TYPE)
        types = types.replace(
            '<Default Extension="xml"',
            f'<Default Extension="bin" ContentType="{VBA_TYPE}" /><Default Extension="xml"',
        )
        rels = (
            out[WORKBOOK_RELS]
            .decode()
            .replace(
                "</Relationships>",
                f'<Relationship Type="{VBA_RELATIONSHIP}" Target="vbaProject.bin" Id="rIdVba" />'
                "</Relationships>",
            )
        )
        if XLSM_WORKBOOK_TYPE not in types or VBA_TYPE not in types or VBA_RELATIONSHIP not in rels:
            raise ValueError("the macro patch didn't apply")
        out[CONTENT_TYPES], out[WORKBOOK_RELS] = types.encode(), rels.encode()
        out[VBA_PART] = INERT_VBA
    return out


def _cached(doc: SheetDoc, ref: str) -> str | None:
    """The cached value written as `<v>` (a number), or None (an uncached formula)."""
    letters = ref.rstrip("0123456789")
    row = doc.rows[int(ref[len(letters) :]) - 1]
    index = _column(letters) - 1
    value = row[index] if index < len(row) else None
    if value is None:
        return None
    if not isinstance(value, int | Decimal) or isinstance(value, bool):
        raise ValueError(f"formula {ref}: a cached value is a number here")
    return shown(value, "xlsx")


def render_xlsx(doc: SheetDoc) -> bytes:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    if sheet is None:
        raise RuntimeError("openpyxl gave no active sheet")
    workbook.remove(sheet)
    before = [s for s in doc.sheets if s.first]
    after = [s for s in doc.sheets if not s.first]
    for extra in before:
        _extra_sheet(workbook, extra)
    order = workbook.create_sheet()
    _order_sheet(doc, order)
    for ref, formula in doc.formulas:
        order[ref] = f"={formula}"
    for extra in after:
        _extra_sheet(workbook, extra)
    workbook.active = len(before)  # the order's sheet (a hidden sheet can't be active)
    workbook.properties.creator = "evals.generate"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return _repack(buffer.getvalue(), doc, f"xl/worksheets/sheet{len(before) + 1}.xml")


def _extra_sheet(workbook: Any, extra: ExtraSheet) -> None:
    sheet = workbook.create_sheet(extra.title)
    _fill(sheet, extra.rows)
    sheet.sheet_state = extra.state


def visible_grid(doc: SheetDoc) -> dict[int, dict[int, str]]:
    """Row -> column -> the text the parser reads: hidden rows and columns left out, the
    source numbering kept (as PR 5 does)."""
    hidden = {_column(c) for c in (*doc.hidden_columns, *doc.zero_width)}
    grid: dict[int, dict[int, str]] = {}
    for number, row in enumerate(doc.rows, start=1):
        if number in doc.hidden_rows:
            continue
        cells = {
            column: shown(value, doc.kind)
            for column, value in enumerate(row, start=1)
            if value is not None and column not in hidden
        }
        if cells:
            grid[number] = cells
    return grid


def _column(letters: str) -> int:
    return int(column_index_from_string(letters))


def render_csv(doc: SheetDoc) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, delimiter=doc.delimiter, lineterminator=doc.newline)
    for row in doc.rows:
        cells = ["" if value is None else shown(value, "csv") for value in row]
        while cells and cells[-1] == "":
            cells.pop()
        writer.writerow(cells)
    data = buffer.getvalue().encode(doc.encoding)
    if doc.bom:
        if doc.encoding not in _BOMS:
            raise ValueError(f"no byte order mark for {doc.encoding}")
        data = _BOMS[doc.encoding] + data
    return data


def render(doc: SheetDoc) -> bytes:
    return render_xlsx(doc) if doc.kind == "xlsx" else render_csv(doc)


def letter(column: int) -> str:
    return str(get_column_letter(column))
