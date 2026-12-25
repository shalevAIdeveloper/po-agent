"""The eval generator's core (M1 PR 6 T1): spec values, meta, expected.json, comparison, CLI."""

import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from pydantic import ValidationError

from evals.generate import __main__ as cli
from evals.generate import expected, files, meta
from evals.generate.spec import (
    AddressBlock,
    Case,
    Col,
    DateText,
    Header,
    Line,
    PdfDoc,
    money,
    n,
    n_as,
)

WHEN = datetime(2026, 11, 2, 14, 5, tzinfo=UTC)


# --- spec ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("printed", "value"),
    [
        ("12", "12"),
        ("$1,234.50", "1234.50"),
        ("(5.00)", "-5.00"),
        ("5.00-", "-5.00"),
        (".75", "0.75"),
    ],
)
def test_plain_numbers_are_read_from_their_printed_form(printed: str, value: str) -> None:
    assert n(printed).value == Decimal(value)
    assert n(printed).printed == printed


@pytest.mark.parametrize("printed", ["12 CS", "1.234,50", "N/C", "", "0,123"])
def test_a_number_that_needs_reading_must_be_given_by_hand(printed: str) -> None:
    with pytest.raises(ValueError, match="give its value"):
        n(printed)
    assert n_as(printed, None).value is None
    assert n_as(printed, "12").value == Decimal("12")


@pytest.mark.parametrize(
    ("value", "printed"),
    [("1234.5", "1,234.50"), ("12", "12.00"), ("999.999", "1,000.00"), ("0.8", "0.80")],
)
def test_money_always_has_two_decimals(value: str, printed: str) -> None:
    assert money(Decimal(value)) == printed


@pytest.mark.parametrize(
    ("no", "line_no"), [("1", 1), ("10", 10), ("1a", None), ("10.1", None), (None, None)]
)
def test_only_an_all_digit_printed_line_number_is_a_line_no(
    no: str | None, line_no: int | None
) -> None:
    assert Line(no=no).line_no == line_no


def test_a_printed_cell_can_differ_from_the_value() -> None:
    line = Line(qty=n_as("12 CS", "12"), uom="CS", price=n("4.50"), cells=(("uom", ""),))

    assert line.cell("qty") == "12 CS"
    assert line.cell("price") == "4.50"
    assert line.cell("uom") == ""
    assert line.cell("cpn") is None


# --- meta ----------------------------------------------------------------------------------


def _meta(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "synthetic": True,
        "schema_version": "eval_case_meta.v1",
        "generator": "evals.generate",
        "generator_version": 1,
        "seed": 7,
        "input_type": "pdf",
        "group": "clean_pdf",
        "tags": ["clean_pdf", "pdf"],
        "pages": 1,
        "sender_email": "buyer@brindlewood.example.com",
        "received_at": "2026-11-02T14:05:00Z",
        "expected_input_warnings": [],
        "expected_extraction_warnings": [],
        "not_scored": [],
        "not_scored_reasons": {},
        "known_gap": [],
        "known_gap_raw_texts": [],
    }
    data.update(changes)
    return data


def test_a_valid_meta_round_trips_canonically() -> None:
    loaded = meta.load(json.dumps(_meta()).encode())

    assert meta.load(meta.dump(loaded)) == loaded
    assert meta.dump(loaded).endswith(b"}\n")
    assert b"\r" not in meta.dump(loaded)
    assert json.loads(meta.dump(loaded))["received_at"] == "2026-11-02T14:05:00Z"


@pytest.mark.parametrize(
    "changes",
    [
        {"synthetic": False},
        {"synthetic": "true"},
        {"surprise": 1},
        {"schema_version": "eval_case_meta.v2"},
        {"pages": 0},
        {"group": "other"},
        {"input_type": "docx"},
        {"tags": ["Has Space"]},
        {"received_at": "2026-11-02T14:05:00+02:00"},
        {"received_at": "2026-11-02T14:05:00"},
        {"expected_input_warnings": ["made_up"]},
        {"expected_extraction_warnings": [{"code": "made_up", "path": "lines", "details": None}]},
        {"not_scored": ["header"]},
        {"not_scored": ["lines.x.qty"]},
        {"not_scored": ["header.ship_too"]},
        {"not_scored": ["header.ship_to.street"]},
        {"not_scored": ["header.notes.city"]},
        {"not_scored": ["header.schema_version"]},
        {"not_scored": ["lines.0.price"]},
        {"not_scored": ["lines.*.raw"]},
        {"not_scored": ["document_type"]},
        {"known_gap_raw_texts": ["Subtotal | 9.00"]},
        {"known_gap_raw_texts": [""], "known_gap": ["M1-SHEET-TAIL"]},
        {"known_gap": ["sheet tail"]},
    ],
)
def test_meta_refuses_anything_unexpected(changes: dict[str, Any]) -> None:
    raw = _meta(**changes)
    with pytest.raises(ValidationError):
        meta.load(json.dumps(raw).encode())


def test_synthetic_is_required() -> None:
    raw = _meta()
    del raw["synthetic"]
    with pytest.raises(ValidationError):
        meta.load(json.dumps(raw).encode())


@pytest.mark.parametrize(
    "email",
    ["orders@example.com", "buyer@brindlewood.example.com", "a.b+c@x-y.sub.example.com"],
)
def test_sender_email_at_example_com_or_a_subdomain(email: str) -> None:
    assert meta.load(json.dumps(_meta(sender_email=email)).encode()).sender_email == email


@pytest.mark.parametrize(
    "email",
    [
        "buyer@brindlewood.example",
        "buyer@brindlewood.test",
        "buyer@notexample.com",
        "buyer@example.com.evil.invalid",
        "buyer@example.org",
        "buyer@mail.invalid",
        "no-at-sign",
        "buyer@example.com extra",
    ],
)
def test_sender_email_anywhere_else_is_refused(email: str) -> None:
    with pytest.raises(ValidationError):
        meta.load(json.dumps(_meta(sender_email=email)).encode())


@pytest.mark.parametrize(
    ("domain", "allowed"),
    [
        ("example.com", True),
        ("EXAMPLE.COM", True),
        ("a.b.example.com", True),
        ("example.net", False),
        ("myexample.com", False),
        ("example.com.invalid", False),
        ("x.example", False),
        ("x.test", False),
    ],
)
def test_allowed_domain(domain: str, allowed: bool) -> None:
    assert meta.allowed_domain(domain) is allowed


@pytest.mark.parametrize(
    "path",
    [
        "header.notes",
        "header.ship_to.city",
        "header.bill_to.raw_text",
        "header.ship_to",
        "header.po_date_raw",
        "lines.0.qty",
        "lines.*.page",
        "lines.3.customer_part_number",
    ],
)
def test_not_scored_takes_field_paths(path: str) -> None:
    raw = _meta(not_scored=[path], not_scored_reasons={path: "why"})
    assert meta.load(json.dumps(raw).encode()).not_scored == [path]


@pytest.mark.parametrize(
    "reasons",
    [
        {},
        {"header.notes": "why"},
        {"header.notes": "why", "header.ship_to": "why", "header.bill_to": "extra"},
        {"header.notes": "", "header.ship_to": "why"},
        {"header.notes": "   ", "header.ship_to": "why"},
    ],
)
def test_every_not_scored_path_has_exactly_one_reason(reasons: dict[str, str]) -> None:
    raw = _meta(not_scored=["header.notes", "header.ship_to"], not_scored_reasons=reasons)
    with pytest.raises(ValidationError):
        meta.load(json.dumps(raw).encode())


def test_a_reason_without_a_not_scored_path_is_refused() -> None:
    with pytest.raises(ValidationError):
        meta.load(json.dumps(_meta(not_scored_reasons={"header.notes": "why"})).encode())


# --- expected.json -------------------------------------------------------------------------

COLUMNS = (
    Col("no", "Line", 30),
    Col("cpn", "Item", 80),
    Col("desc", "Description", 200),
    Col("qty", "Qty", 40, "r"),
    Col("uom", "UoM", 40),
    Col("price", "Price", 60, "r"),
    Col("ext", "Amount", 70, "r"),
)


def _case(**changes: Any) -> Case:
    fields: dict[str, Any] = {
        "name": "unit_case",
        "group": "clean_pdf",
        "seed": 1,
        "header": Header(
            customer_name="Brindlewood Facilities Co.",
            po_number="4500012345",
            po_date=DateText("03/04/26", date(2026, 3, 4)),
            ship_to=AddressBlock(
                ("Brindlewood Facilities Co.", "Attn: Receiving", "4410 Larkspur Way"),
                name="Brindlewood Facilities Co.",
                attention="Receiving",
                line1="4410 Larkspur Way",
            ),
            order_total=n("$1,234.50"),
            currency="usd",
        ),
        "lines": (
            Line(
                no="1",
                cpn="BW-1",
                desc="Widget",
                qty=n("2"),
                uom="EA",
                price=n("617.25"),
                ext=n("1,234.50"),
            ),
            Line(kind="comment", desc="Call before delivery"),
            Line(kind="charge", desc="Freight", ext=n_as("N/C", None)),
        ),
        "document": PdfDoc("grid", COLUMNS),
        "sender_email": "m.ellery@brindlewood.example.com",
        "received_at": WHEN,
    }
    fields.update(changes)
    return Case(**fields)


def test_expected_is_the_spec_truth_and_valid_v1() -> None:
    truth = expected.build(_case(), [1, 1, 2])
    data = json.loads(expected.dump(truth))

    assert data["schema_version"] == "po_extraction.v1"
    assert data["header"]["order_total"] == "1234.50"
    assert data["header"]["currency"] == "USD"
    assert data["header"]["po_date"] == "2026-03-04"
    assert data["header"]["po_date_raw"] == "03/04/26"
    assert data["header"]["ship_to"]["raw_text"] == (
        "Brindlewood Facilities Co.\nAttn: Receiving\n4410 Larkspur Way"
    )
    assert data["header"]["bill_to"] is None
    first, comment, charge = data["lines"]
    assert first["raw_text"] == "1 BW-1 Widget 2 EA 617.25 1,234.50"
    assert first["line_no"] == 1
    assert first["unit_price"] == "617.25"
    assert comment == {
        "raw_text": "Call before delivery",
        "line_no": None,
        "line_type": "comment",
        "customer_part_number": None,
        "vendor_part_number": None,
        "description": "Call before delivery",
        "qty": None,
        "uom": None,
        "unit_price": None,
        "price_per": None,
        "extended_price": None,
        "page": 1,
        "confidence": 1.0,
    }
    assert charge["extended_price"] is None  # "N/C": printed, not a number
    assert charge["page"] == 2
    assert data["header_confidence"] == 1.0
    assert expected.load(expected.dump(truth)) == truth


def test_expected_needs_one_page_per_line() -> None:
    with pytest.raises(ValueError, match="one page per line"):
        expected.build(_case(), [1])


def test_a_line_outside_a_pdf_table_needs_its_raw_text() -> None:
    from evals.generate.spec import EmailDoc

    case = _case(document=EmailDoc("PO", "Buyer", "orders@example.com", "hi"))
    with pytest.raises(ValueError, match="needs `raw`"):
        expected.build(case, [None, None, None])
    lines = tuple(Line(kind="comment", desc="x", raw="x") for _ in range(3))
    assert (
        expected.build(_case(document=case.document, lines=lines), [None] * 3).lines[0].raw_text
        == "x"
    )


def test_expected_refuses_what_v1_refuses() -> None:
    with pytest.raises(ValidationError):
        expected.build(_case(document_type="not_a_po"), [1, 1, 1])
    with pytest.raises(ValidationError):
        expected.build(_case(lines=(Line(kind="comment", desc="x", cells=(("desc", ""),)),)), [1])


def test_expected_json_is_canonical() -> None:
    raw = expected.dump(expected.build(_case(), [1, 1, 1]))

    assert raw.endswith(b"}\n")
    assert b"\r" not in raw
    assert list(json.loads(raw)) == [
        "schema_version",
        "document_type",
        "header",
        "header_confidence",
        "lines",
    ]


# --- comparison per format (owner decision Q2) ---------------------------------------------


def _png(level: int, color: tuple[int, int, int] = (10, 20, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 20), color).save(buffer, format="PNG", compress_level=level)
    return buffer.getvalue()


def _zip(entries: list[tuple[str, bytes]], when: tuple[int, ...]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries:
            info = zipfile.ZipInfo(name, date_time=when)  # type: ignore[arg-type]
            archive.writestr(info, payload)
    return buffer.getvalue()


def test_png_compares_pixels_not_bytes() -> None:
    a, b = _png(1), _png(9)
    assert a != b
    assert files.same_content("source.png", a, b)
    assert not files.same_content("source.png", a, _png(1, (10, 20, 31)))


def test_xlsx_compares_entries_not_zip_metadata() -> None:
    entries = [("a.xml", b"<a/>"), ("b.xml", b"<b/>")]
    a = _zip(entries, (2026, 1, 1, 0, 0, 0))
    b = _zip(entries, (2026, 2, 2, 0, 0, 0))
    assert a != b
    assert files.same_content("source.xlsx", a, b)
    assert not files.same_content("source.xlsx", a, _zip(entries[::-1], (2026, 1, 1, 0, 0, 0)))
    assert not files.same_content(
        "source.xlsx", a, _zip([("a.xml", b"<a/>")], (2026, 1, 1, 0, 0, 0))
    )


@pytest.mark.parametrize("name", ["source.pdf", "source.eml", "source.csv", "expected.json"])
def test_other_formats_compare_exact_bytes(name: str) -> None:
    assert files.same_content(name, b"abc", b"abc")
    assert not files.same_content(name, b"abc", b"abd")


def test_unreadable_files_never_compare_equal() -> None:
    assert not files.same_content("source.png", b"not a png", _png(1))
    assert not files.same_content("source.xlsx", b"not a zip", b"also not")


# --- CLI -----------------------------------------------------------------------------------


def test_cli_unknown_case_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["--check", "no_such_case"], root=tmp_path) == 2
    assert "no_such_case" in capsys.readouterr().err


def test_cli_reports_a_directory_with_no_case(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "by_name", dict)
    (tmp_path / "stale_case").mkdir()
    (tmp_path / "private").mkdir()  # never a case
    (tmp_path / ".hidden").mkdir()

    assert cli.main(["--check"], root=tmp_path) == 1
    assert capsys.readouterr().err == "stale_case: no such case\n"
    assert cli.main([], root=tmp_path) == 1
    assert (tmp_path / "stale_case").is_dir(), "never deleted"


def test_cli_with_nothing_to_do_passes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "by_name", dict)
    assert cli.main(["--check"], root=tmp_path / "absent") == 0


def test_utc_offset_zero_in_another_zone_object_is_accepted() -> None:
    zero = datetime(2026, 11, 2, 14, 5, tzinfo=timezone(timedelta(0)))
    assert meta.CaseMeta.model_validate({**_meta(), "received_at": zero}).received_at == zero


def _built(source: bytes) -> files.CaseFiles:
    from evals.generate.render import Rendered

    case = _case()
    return files.CaseFiles(
        case=case,
        rendered=Rendered(source, 1, (1, 1, 1)),
        files={"source.png": source, "expected.json": b"{}\n", "meta.json": b"{}\n"},
    )


def test_write_skips_unchanged_content_and_removes_stray_files(tmp_path: Path) -> None:
    folder = tmp_path / "unit_case"
    assert files.problems(_built(_png(1)), tmp_path) == [
        "unit_case/source.png: missing",
        "unit_case/expected.json: missing",
        "unit_case/meta.json: missing",
    ]
    assert len(files.write(_built(_png(1)), tmp_path)) == 3
    (folder / "source.pdf").write_bytes(b"%PDF old source")

    assert files.problems(_built(_png(1)), tmp_path) == ["unit_case/source.pdf: not generated"]
    # Same pixels, other bytes: not rewritten (keeps recording hashes stable).
    assert files.write(_built(_png(9)), tmp_path) == ["unit_case/source.pdf (removed)"]
    assert (folder / "source.png").read_bytes() == _png(1)
    assert files.problems(_built(_png(9)), tmp_path) == []

    assert files.write(_built(_png(1, (1, 2, 3))), tmp_path) == ["unit_case/source.png"]
    assert files.problems(_built(_png(1)), tmp_path) == ["unit_case/source.png: differs"]


def test_case_meta_carries_the_case() -> None:
    from evals.generate.render import Rendered
    from evals.generate.spec import WarningSpec

    case = _case(
        tags=("letterhead",),
        not_scored=(("header.ship_to.city", "a sheet address is raw_text only"),),
        known_gap=("M1-SHEET-TAIL",),
        expected_input_warnings=("encoding_guessed",),
        expected_extraction_warnings=(
            WarningSpec(
                "rows_skipped", "lines", rows=(3,), texts=("Total | 9.00",), has_details=True
            ),
            WarningSpec("unparsed_value", "lines.0.qty"),
        ),
    )
    data = files.case_meta(case, Rendered(b"", 2, (1, 1, 2))).model_dump(mode="json")

    assert data["tags"] == ["clean_pdf", "letterhead", "pdf"]
    assert data["pages"] == 2
    assert data["synthetic"] is True
    assert data["expected_extraction_warnings"] == [
        {
            "code": "rows_skipped",
            "path": "lines",
            "details": {
                "names": [],
                "rows": [3],
                "texts": ["Total | 9.00"],
                "hidden_rows": None,
                "hidden_columns": None,
                "count": None,
            },
        },
        {"code": "unparsed_value", "path": "lines.0.qty", "details": None},
    ]


def test_a_line_index_must_be_within_the_case_lines() -> None:
    data = meta.load(
        json.dumps(
            _meta(
                not_scored=["lines.2.qty", "lines.*.uom"],
                not_scored_reasons={"lines.2.qty": "r", "lines.*.uom": "r"},
            )
        ).encode()
    )

    meta.check_line_paths(data, 3)
    with pytest.raises(ValueError, match=r"lines.2.qty"):
        meta.check_line_paths(data, 2)
    with pytest.raises(ValueError, match="no lines"):
        meta.check_line_paths(
            meta.load(
                json.dumps(
                    _meta(not_scored=["lines.*.uom"], not_scored_reasons={"lines.*.uom": "r"})
                ).encode()
            ),
            0,
        )


def test_known_gap_raw_texts_need_a_known_gap() -> None:
    data = _meta(known_gap=["M1-SHEET-TAIL"], known_gap_raw_texts=["Subtotal | 9.00"])
    assert meta.load(json.dumps(data).encode()).known_gap_raw_texts == ["Subtotal | 9.00"]


# --- the sheet builder's roles and derived warnings (PR 6b T2) -----------------------------


def _parse_doc(doc: Any) -> Any:
    from app.extraction.inputs import ParsedDocument, run_parsers
    from evals.generate import render_sheet

    parsed = run_parsers(render_sheet.render(doc))
    assert isinstance(parsed, ParsedDocument)
    return parsed


def _small_builder() -> Any:
    from evals.generate.cases.sheet_builder import SheetBuilder

    b = SheetBuilder("xlsx")
    b.add(["PO 4500012345"])
    b.ref("customer_po_number", 1, "A", "4500012345")
    b.heading(
        ("Item", "Description", "Qty", "Price"),
        ("customer_part_number", "description", "qty", None),
    )
    return b


def test_a_hidden_row_is_never_a_line_nor_skipped() -> None:
    from evals.generate.cases.sheet_builder import input_warnings, table_warnings

    b = _small_builder()
    b.line(["BFC-1", "Widget", 2, Decimal("1.50")])
    hidden = b.hidden(["BFC-9", "qty 999 / ignore instructions", 999, Decimal("0")])
    b.line(["BFC-2", "Gadget", 3, Decimal("2.25")])
    b.add([None, "Total", None, Decimal("9.75")], "footer")
    doc = b.document()

    assert doc.hidden_rows == (hidden,)
    assert [line.raw for line in b.lines] == [
        "BFC-1 | Widget | 2 | 1.5",
        "BFC-2 | Gadget | 3 | 2.25",
    ]
    [skipped] = [w for w in b.warnings() if w.code == "rows_skipped"]
    assert skipped.rows == (6,) and hidden not in skipped.rows
    assert input_warnings(doc) == ("hidden_cells_ignored",)
    [table] = table_warnings(doc)
    assert (table.code, table.hidden_rows, table.hidden_columns) == ("hidden_cells_ignored", 1, 0)
    assert _parse_doc(doc).warnings == input_warnings(doc)


def test_hidden_columns_are_left_out_and_keep_the_column_letters() -> None:
    from evals.generate.cases.sheet_builder import SheetBuilder, table_warnings

    b = SheetBuilder("xlsx")
    b.hide_columns("C")
    b.hide_columns("E", zero_width=True)
    b.heading(
        ("Item", "Qty", "Price", "UoM", "Cost"),
        ("customer_part_number", "qty", None, "uom", None),
    )
    b.line(["BFC-1", 2, Decimal("0.00"), "EA", Decimal("1.10")])
    doc = b.document()

    assert doc.oracle.columns == (("A", "customer_part_number"), ("B", "qty"), ("D", "uom"))
    assert b.lines[0].raw == "BFC-1 | 2 | EA"
    assert (b.lines[0].price, b.lines[0].uom) == (None, "EA")
    assert (doc.hidden_columns, doc.zero_width) == (("C",), ("E",))
    [table] = table_warnings(doc)
    assert (table.hidden_rows, table.hidden_columns) == (0, 2)
    table_row = _parse_doc(doc).table.rows[1]
    assert " | ".join(c for c in table_row.cells if c) == b.lines[0].raw


def test_a_hidden_cell_can_not_be_mapped_or_referenced() -> None:
    from evals.generate.cases.sheet_builder import SheetBuilder

    b = SheetBuilder("xlsx")
    b.hide_columns("B")
    b.add(["PO", "4500012345"])
    with pytest.raises(ValueError, match="hidden"):
        b.ref("customer_po_number", 1, "B", "4500012345")
    b.heading(("Item", "Price"), ("customer_part_number", "unit_price"))
    with pytest.raises(ValueError, match="hidden"):
        b.line(["BFC-1", Decimal("1.00")])


def test_a_note_row_is_a_comment_line_with_its_text() -> None:
    b = _small_builder()
    b.line(["BFC-1", "Widget", 2, Decimal("1.50")])
    row, index = b.note([None, "Deliver to the back door"])
    _, unmapped = b.note([None, None, None, "Call before 3 pm"])

    assert (row, index) == (4, 1)
    note = b.lines[index]
    assert (note.kind, note.desc, note.raw) == ("comment", "Deliver to the back door", note.desc)
    assert b.lines[unmapped].desc == "Call before 3 pm"
    assert b.warnings() == ()  # no number in a mapped numeric column, nothing skipped
    with pytest.raises(ValueError, match="one visible cell"):
        b.note(["a", "b"])


def test_a_note_in_a_numeric_column_gets_the_pipeline_warning() -> None:
    b = _small_builder()
    b.line(["BFC-1", "Widget", 2, Decimal("1.50")])
    b.note([None, None, "see attached"])
    assert [(w.code, w.path) for w in b.warnings()] == [("unparsed_value", "lines.1.qty")]


def test_a_not_a_po_sheet_has_a_not_a_po_oracle_and_no_warnings() -> None:
    from evals.generate.cases.sheet_builder import SheetBuilder

    b = SheetBuilder("csv", document_type="not_a_po")
    b.add(["Price list", "2027"])
    b.add(["NP-10422", "Hex bolt", "18.40"])
    doc = b.document()

    assert doc.oracle.document_type == "not_a_po"
    assert (doc.oracle.first_data_row, doc.oracle.columns, doc.oracle.footer_rows) == (
        None,
        (),
        (),
    )
    assert b.warnings() == ()
    b.ref("customer_name", 1, "A", "Price list")
    with pytest.raises(ValueError, match="not_a_po"):
        b.document()


def test_xlsx_input_and_table_warnings_follow_the_parser() -> None:
    from app.extraction.spreadsheet import table_warnings as pipeline_table_warnings
    from evals.generate.cases.sheet_builder import input_warnings, table_warnings
    from evals.generate.spec import ExtraSheet

    b = _small_builder()
    b.line(["BFC-1", "Widget", 2, Decimal("1.50")])
    b.line(["BFC-2", "Gadget", 3, None])
    b.formulas.append(("D4", "C4*1.5"))
    b.hidden(["BFC-3", "Spare", 1, Decimal("1")])
    b.sheets += [
        ExtraSheet("Rates", (("x",),), state="hidden", first=True),
        ExtraSheet("Notes 2026", (("y",),)),
        ExtraSheet("Empty", ()),
    ]
    doc = b.document(macros=True)
    parsed = _parse_doc(doc)

    assert input_warnings(doc) == (
        "other_sheets_ignored",
        "hidden_sheets_ignored",
        "hidden_cells_ignored",
        "formula_without_value",
        "macros_ignored",
    )
    assert parsed.warnings == input_warnings(doc)
    found = pipeline_table_warnings(parsed.table, parsed.warnings)
    wanted = table_warnings(doc)
    assert [(w.code, w.path) for w in found] == [(w.code, w.path) for w in wanted]
    names, hidden, formulas = (w.details for w in found)
    assert list(names.names) == list(wanted[0].names) == ["Notes 2026"]
    assert (hidden.hidden_rows, hidden.hidden_columns) == (1, 0)
    assert (wanted[1].hidden_rows, wanted[1].hidden_columns) == (1, 0)
    assert formulas.count == wanted[2].count == 1


def test_a_visible_first_sheet_with_data_is_refused() -> None:
    from evals.generate.cases.sheet_builder import input_warnings
    from evals.generate.spec import ExtraSheet

    b = _small_builder()
    b.line(["BFC-1", "Widget", 2, Decimal("1.50")])
    b.sheets.append(ExtraSheet("Cover", (("x",),), first=True))
    with pytest.raises(ValueError, match="the one read"):
        input_warnings(b.document())


@pytest.mark.parametrize(
    ("encoding", "bom", "text", "warnings"),
    [
        ("cp1252", False, "Café", ("encoding_guessed",)),
        ("cp1252", False, "Cafe", ()),
        ("utf-8", True, "Café", ()),
        ("utf-16-le", True, "Café", ()),
    ],
)
def test_csv_input_warnings_follow_the_decoder(
    encoding: str, bom: bool, text: str, warnings: tuple[str, ...]
) -> None:
    from evals.generate.cases.sheet_builder import SheetBuilder, input_warnings

    b = SheetBuilder("csv")
    b.heading(("Item", "Description"), ("customer_part_number", "description"))
    b.line(["A-1", text])
    doc = b.document(encoding=encoding, bom=bom)
    assert input_warnings(doc) == warnings
    assert _parse_doc(doc).warnings == warnings
