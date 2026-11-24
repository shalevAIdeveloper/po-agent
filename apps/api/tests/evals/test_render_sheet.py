"""Spreadsheet cases (M1 PR 6 T7): the parser reads exactly the grid the spec holds."""

import io
import re
import zipfile
from typing import Any

import pytest

from app.extraction.inputs import ParsedDocument, run_parsers
from evals.generate import render_sheet
from evals.generate.cases import CASES
from evals.generate.spec import AutoFilter, Case, ExtraSheet, Oracle, SheetDoc
from evals.run import FIXTURES_DIR

SHEETS = [pytest.param(c, id=c.name) for c in CASES if isinstance(c.document, SheetDoc)]
XLSX = [p for p in SHEETS if p.values[0].input_type == "xlsx"]  # type: ignore[union-attr]
CSV = [p for p in SHEETS if p.values[0].input_type == "csv"]  # type: ignore[union-attr]


def _doc(case: Case) -> SheetDoc:
    assert isinstance(case.document, SheetDoc)
    return case.document


def _source(case: Case) -> bytes:
    return (FIXTURES_DIR / case.name / case.source_name).read_bytes()


@pytest.mark.parametrize("case", SHEETS)
def test_the_parser_reads_exactly_the_spec_grid(case: Case) -> None:
    parsed = run_parsers(_source(case))
    assert isinstance(parsed, ParsedDocument)
    assert parsed.table is not None
    read = {
        row.number: {
            column: cell
            for column, cell in zip(parsed.table.columns, row.cells, strict=True)
            if cell is not None
        }
        for row in parsed.table.rows
    }
    assert read == render_sheet.visible_grid(_doc(case))


@pytest.mark.parametrize("case", SHEETS)
def test_a_sheet_renders_the_same_bytes_twice(case: Case) -> None:
    assert render_sheet.render(_doc(case)) == render_sheet.render(_doc(case))


@pytest.mark.parametrize("case", XLSX)
def test_the_xlsx_package_is_normalized(case: Case) -> None:
    with zipfile.ZipFile(io.BytesIO(_source(case))) as archive:
        infos = archive.infolist()
        core = archive.read("docProps/core.xml").decode()
    names = [i.filename for i in infos]
    assert names == sorted(names)
    assert {i.date_time for i in infos} == {(2026, 11, 1, 0, 0, 0)}
    assert {i.create_system for i in infos} == {3}
    assert core.count(render_sheet.FIXED_TIME) == 2


def test_merged_cells_and_a_date_cell_are_really_in_the_xlsx() -> None:
    by_name = {c.name: c for c in CASES}
    with zipfile.ZipFile(io.BytesIO(_source(by_name["xlsx_merged_cells"]))) as archive:
        sheet = archive.read("xl/worksheets/sheet1.xml").decode()
    assert '<mergeCell ref="A1:H1"' in sheet
    assert '<mergeCell ref="C5:D5"' in sheet
    with zipfile.ZipFile(io.BytesIO(_source(by_name["xlsx_header_block_row9"]))) as archive:
        sheet = archive.read("xl/worksheets/sheet1.xml").decode()
    assert '<c r="B4" s="1" t="n"><v>46338</v></c>' in sheet  # a date serial, not text


@pytest.mark.parametrize("case", CSV)
def test_csv_bytes_use_the_case_delimiter_and_crlf(case: Case) -> None:
    data = _source(case)
    doc = _doc(case)
    text = data.decode(doc.encoding)
    assert not data.startswith(b"\xef\xbb\xbf")
    records = text.split("\r\n")
    assert records[-1] == ""
    assert doc.delimiter in records[0]


def test_the_quoted_csv_keeps_commas_quotes_and_a_line_break_inside_fields() -> None:
    case = next(c for c in CASES if c.name == "csv_comma_quoted_fields")
    text = _source(case).decode()
    assert '"Rope, 1/2"" nylon, ""marine grade"", 600 ft"' in text
    assert '"Battery charger, 12V\nwith clamps and cables"' in text


# --- the renderer's XLSX features (PR 6b T1a) -----------------------------------------------


def _unit_doc(**options: Any) -> SheetDoc:
    rows = tuple((f"A{r}", f"B{r}", r * 10, f"D{r}") for r in range(1, 7))
    return SheetDoc("xlsx", rows, Oracle(first_data_row=2, columns=()), **options)


def _xml(data: bytes, name: str = "xl/worksheets/sheet1.xml") -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(name).decode()


def _read(data: bytes) -> tuple[ParsedDocument, dict[int, dict[int, str]]]:
    parsed = run_parsers(data)
    assert isinstance(parsed, ParsedDocument)
    assert parsed.table is not None
    grid = {
        row.number: {
            c: cell for c, cell in zip(parsed.table.columns, row.cells, strict=True) if cell
        }
        for row in parsed.table.rows
    }
    return parsed, grid


def test_hidden_rows_and_columns_are_in_the_xml_and_never_read() -> None:
    doc = _unit_doc(hidden_rows=(3,), hidden_columns=("B",), zero_width=("D",))
    data = render_sheet.render(doc)
    sheet = _xml(data)

    assert '<row r="3" hidden="1">' in sheet
    assert re.search(r'<col hidden="1"[^>]* min="2" max="2"', sheet)
    assert re.search(r'<col width="0" customWidth="1" min="4" max="4"', sheet)
    assert "hidden" not in re.search(r"<col [^>]*min=\"4\"[^>]*>", sheet).group(0)  # type: ignore[union-attr]
    parsed, grid = _read(data)
    assert grid == render_sheet.visible_grid(doc)
    assert 3 not in grid and all(set(cells) == {1, 3} for cells in grid.values())
    assert parsed.warnings == ("hidden_cells_ignored",)
    assert parsed.table is not None
    assert (parsed.table.hidden_rows, parsed.table.hidden_columns) == (1, 2)


def test_an_autofilter_hides_its_rows_with_the_hidden_attribute() -> None:
    doc = _unit_doc(autofilter=AutoFilter("A1:D6", 0, ("A2", "A4", "A6")), hidden_rows=(3, 5))
    data = render_sheet.render(doc)
    sheet = _xml(data)

    assert '<autoFilter ref="A1:D6">' in sheet
    assert re.search(r'<filterColumn colId="0"[^>]*><filters[^>]*><filter val="A2" />', sheet)
    assert '<row r="3" hidden="1">' in sheet and '<row r="5" hidden="1">' in sheet
    _, grid = _read(data)
    assert grid == render_sheet.visible_grid(doc)
    assert sorted(grid) == [1, 2, 4, 6]


def test_zero_height_hides_rows_without_a_hidden_attribute() -> None:
    doc = _unit_doc(zero_height=True, hidden_rows=(2, 4))
    data = render_sheet.render(doc)
    sheet = _xml(data)

    assert re.search(r'<sheetFormatPr [^>]*zeroHeight="1"', sheet)
    assert 'hidden="1"' not in sheet
    assert '<row r="2">' in sheet and '<row r="4">' in sheet  # no custom height
    assert '<row r="3" ht="15" customHeight="1">' in sheet
    parsed, grid = _read(data)
    assert sorted(grid) == [1, 3, 5, 6] and grid == render_sheet.visible_grid(doc)
    assert parsed.table is not None and parsed.table.hidden_rows == 2


def test_extra_sheets_visible_and_a_hidden_first_sheet() -> None:
    doc = _unit_doc(
        sheets=(
            ExtraSheet("Old rates", (("x", 1),), state="hidden", first=True),
            ExtraSheet("Notes", (("y",),)),
        )
    )
    data = render_sheet.render(doc)
    workbook = _xml(data, "xl/workbook.xml")

    assert re.search(r'<sheet name="Old rates" sheetId="1" state="hidden"', workbook)
    assert re.search(r'<sheet name="Order" sheetId="2" state="visible"', workbook)
    assert re.search(r'<sheet name="Notes" sheetId="3" state="visible"', workbook)
    assert 'activeTab="1"' in workbook
    parsed, grid = _read(data)
    assert grid == render_sheet.visible_grid(doc)
    assert parsed.warnings == ("other_sheets_ignored", "hidden_sheets_ignored")
    assert parsed.table is not None and parsed.table.other_sheets == ("Notes",)


@pytest.mark.parametrize(
    "options",
    [
        {"zero_height": True},
        {"hidden_columns": ("B",), "zero_width": ("B",)},
        {"hidden_rows": (9,)},
    ],
)
def test_contradictory_hidden_options_are_refused(options: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        render_sheet.render(_unit_doc(**options))


def test_every_xlsx_feature_renders_the_same_bytes_twice() -> None:
    doc = _unit_doc(
        hidden_rows=(5,),
        hidden_columns=("B",),
        zero_width=("D",),
        autofilter=AutoFilter("A1:D6", 0, ("A2",)),
        sheets=(ExtraSheet("Rates", (("x",),), state="hidden", first=True),),
    )
    assert render_sheet.render(doc) == render_sheet.render(doc)
