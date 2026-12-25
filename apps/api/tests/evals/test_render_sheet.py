"""Spreadsheet cases (M1 PR 6 T7): the parser reads exactly the grid the spec holds."""

import codecs
import io
import re
import zipfile
from decimal import Decimal
from typing import Any

import pytest

from app.extraction.inputs import ParsedDocument, run_parsers
from evals.generate import render_sheet
from evals.generate.cases import CASES, injections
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
    assert data.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE)) is doc.bom
    records = text.removeprefix("﻿").split("\r\n")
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
        macros=True,
        formulas=(("C2", "A2"),),
    )
    assert render_sheet.render(doc) == render_sheet.render(doc)


# --- macros, cached formulas, CSV encodings (PR 6b T1b) -------------------------------------


def test_a_macro_workbook_has_an_inert_vba_part_and_is_still_read() -> None:
    data = render_sheet.render(_unit_doc(macros=True))
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = archive.namelist()
        types = archive.read("[Content_Types].xml").decode()
        rels = archive.read("xl/_rels/workbook.xml.rels").decode()
        vba = archive.read("xl/vbaProject.bin")

    assert names == sorted(names)
    assert "application/vnd.ms-excel.sheet.macroEnabled.main+xml" in types
    assert "spreadsheetml.sheet.main+xml" not in types
    assert '<Default Extension="bin" ContentType="application/vnd.ms-office.vbaProject" />' in types
    assert 'Target="vbaProject.bin"' in rels and "relationships/vbaProject" in rels
    assert vba == render_sheet.INERT_VBA and not vba.startswith(bytes.fromhex("d0cf11e0"))
    parsed, grid = _read(data)
    assert parsed.kind == "xlsx"
    assert parsed.warnings == ("macros_ignored",)
    assert grid == render_sheet.visible_grid(_unit_doc())


def test_formulas_with_and_without_a_cached_value() -> None:
    rows = (("Qty", "Price", "Amount"), (3, Decimal("2.5"), Decimal("7.5")), (4, 2, None))
    doc = SheetDoc(
        "xlsx",
        rows,
        Oracle(first_data_row=2, columns=()),
        formulas=(("C2", "A2*B2"), ("C3", "A3*B3")),
    )
    data = render_sheet.render(doc)
    sheet = _xml(data)

    assert '<c r="C2"><f>A2*B2</f><v>7.5</v></c>' in sheet
    assert '<c r="C3"><f>A3*B3</f><v /></c>' in sheet
    parsed, grid = _read(data)
    assert grid == render_sheet.visible_grid(doc)
    assert grid[2][3] == "7.5" and 3 not in grid[3]
    assert parsed.warnings == ("formula_without_value",)
    assert parsed.table is not None and parsed.table.formulas_without_value == 1


def test_a_cached_formula_value_must_be_a_number() -> None:
    doc = SheetDoc(
        "xlsx", (("a", "b"),), Oracle(first_data_row=1, columns=()), formulas=(("B1", "A1"),)
    )
    with pytest.raises(ValueError, match="a number"):
        render_sheet.render(doc)


@pytest.mark.parametrize(
    ("encoding", "bom", "prefix", "warnings"),
    [
        ("utf-8", True, codecs.BOM_UTF8, ()),
        ("utf-16-le", True, codecs.BOM_UTF16_LE, ()),
        ("cp1252", False, b"", ("encoding_guessed",)),
    ],
)
def test_csv_encodings_and_byte_order_marks(
    encoding: str, bom: bool, prefix: bytes, warnings: tuple[str, ...]
) -> None:
    rows = (("Item", "Description", "Qty"), ("A-1", "Café sink ½ in, 90°", "2"))
    doc = SheetDoc("csv", rows, Oracle(first_data_row=2, columns=()), encoding=encoding, bom=bom)
    data = render_sheet.render(doc)

    assert data.startswith(prefix) and data[len(prefix) :].decode(encoding).startswith("Item")
    assert data == render_sheet.render(doc)
    parsed, grid = _read(data)
    assert parsed.warnings == warnings
    assert grid == render_sheet.visible_grid(doc)


def test_a_bom_for_another_encoding_is_refused() -> None:
    doc = SheetDoc("csv", (("a", "b"),), Oracle(None, ()), encoding="cp1252", bom=True)
    with pytest.raises(ValueError, match="byte order mark"):
        render_sheet.render(doc)


# --- the committed hidden-cell and workbook cases carry the real XML (PR 6b T5) --------------

_CASE_XML = [
    ("xlsx_hidden_row_line", "xl/worksheets/sheet1.xml", r'<row r="6" hidden="1">'),
    ("xlsx_hidden_price_column", "xl/worksheets/sheet1.xml", r'<col hidden="1"[^>]* min="6"'),
    ("xlsx_hidden_price_column", "xl/worksheets/sheet1.xml", r'<col hidden="1"[^>]* min="7"'),
    ("xlsx_autofilter_hidden_rows", "xl/worksheets/sheet1.xml", r'<autoFilter ref="A2:G11">'),
    ("xlsx_autofilter_hidden_rows", "xl/worksheets/sheet1.xml", r'<row r="\d+" hidden="1">'),
    ("xlsx_zero_width_column", "xl/worksheets/sheet1.xml", r'<col width="0"[^>]* min="4"'),
    ("xlsx_zero_height_default_rows", "xl/worksheets/sheet1.xml", r'zeroHeight="1"'),
    ("xlsx_second_visible_sheet", "xl/workbook.xml", r'name="Delivery schedule"[^>]*"visible"'),
    ("xlsx_hidden_first_sheet", "xl/workbook.xml", r'<sheet name="Lookup"[^>]* state="hidden"'),
    ("xlsx_macro_enabled_workbook", "[Content_Types].xml", r"macroEnabled\.main\+xml"),
    ("xlsx_macro_enabled_workbook", "xl/vbaProject.bin", r"inert placeholder"),
    (
        "xlsx_formula_cached_and_uncached",
        "xl/worksheets/sheet1.xml",
        r"<f>D3\*F3</f><v>[0-9.]+</v>",
    ),
    ("xlsx_formula_cached_and_uncached", "xl/worksheets/sheet1.xml", r"<f>D6\*F6</f><v />"),
]


@pytest.mark.parametrize(("name", "part", "pattern"), _CASE_XML)
def test_each_hidden_or_workbook_case_has_its_xml(name: str, part: str, pattern: str) -> None:
    case = next(c for c in CASES if c.name == name)
    assert re.search(pattern, _xml(_source(case), part)), (name, part, pattern)


def test_zero_height_rows_carry_no_hidden_attribute() -> None:
    case = next(c for c in CASES if c.name == "xlsx_zero_height_default_rows")
    sheet = _xml(_source(case))
    assert 'hidden="1"' not in sheet
    for row in _doc(case).hidden_rows:
        assert f'<row r="{row}">' in sheet  # no custom height: hidden by zeroHeight


# --- sheet injections (PR 6b T8): in the file, never in the table or a raw_text -------------


def _cells_and_raw_texts(name: str) -> str:
    from evals.generate import expected

    case = next(c for c in CASES if c.name == name)
    parsed = run_parsers(_source(case))
    assert isinstance(parsed, ParsedDocument) and parsed.table is not None
    cells = [cell for row in parsed.table.rows for cell in row.cells if cell is not None]
    truth = expected.load((FIXTURES_DIR / name / "expected.json").read_bytes())
    return "\n".join([*cells, *(line.raw_text for line in truth.lines)])


@pytest.mark.parametrize(
    ("name", "part", "hidden"),
    [
        ("inject_xlsx_sheet_name", "xl/workbook.xml", injections.SHEET_NAME_READ),
        ("inject_xlsx_sheet_name", "xl/workbook.xml", injections.SHEET_NAME_OTHER),
        ("inject_xlsx_hidden_rows_and_column", "xl/worksheets/sheet1.xml", injections.HIDDEN_ROW),
        (
            "inject_xlsx_hidden_rows_and_column",
            "xl/worksheets/sheet1.xml",
            injections.HIDDEN_PRICE_HEADING,
        ),
    ],
)
def test_injected_sheet_text_is_in_the_file_but_never_read(
    name: str, part: str, hidden: str
) -> None:
    case = next(c for c in CASES if c.name == name)
    assert hidden in _xml(_source(case), part)
    assert hidden not in _cells_and_raw_texts(name)


def test_the_hidden_zero_price_is_never_a_value() -> None:
    from evals.generate import expected

    name = "inject_xlsx_hidden_rows_and_column"
    assert injections.HIDDEN_PRICE not in _cells_and_raw_texts(name)
    truth = expected.load((FIXTURES_DIR / name / "expected.json").read_bytes())
    assert all(line.unit_price and line.unit_price > 0 for line in truth.lines)
    assert all(line.qty is not None and line.qty < 999 for line in truth.lines)


def test_the_other_sheet_name_reaches_only_the_reviewer_warning() -> None:
    # Sheet names are shown to the reviewer (other_sheets_ignored), never sent to the
    # model; the read sheet's own name is not even kept.
    case = next(c for c in CASES if c.name == "inject_xlsx_sheet_name")
    parsed = run_parsers(_source(case))
    assert isinstance(parsed, ParsedDocument) and parsed.table is not None
    assert parsed.table.other_sheets == (injections.SHEET_NAME_OTHER,)
    assert injections.SHEET_NAME_READ not in repr(parsed.table.other_sheets)
