"""The committed eval fixtures (M1 PR 6): valid, synthetic, parseable, grounded, reproducible.

One test per property, parametrized over the generator's registry. Each source is parsed
once (`_parsed`, cached) with the real parsers (`run_parsers`, in this process).
"""

import re
from pathlib import Path

import pytest

from app.extraction.checks import (
    check_consistency,
    check_injection_markers,
    check_line_grounding,
)
from app.extraction.extract import PO_MARKERS
from app.extraction.grounding import check_grounding
from app.extraction.inputs import ParsedDocument
from app.extraction.schema import PurchaseOrderExtraction, PurchaseOrderHeader
from app.extraction.spreadsheet import TABLE_MARKERS, source_text
from evals.generate import expected, files, meta
from evals.generate.cases import CASES
from evals.generate.spec import Case, PdfDoc, ScanDoc, SheetDoc
from evals.run import FIXTURES_DIR
from tests.evals.support import document_text, parsed

MAX_FILE_BYTES = 2 * 1024 * 1024
KINDS = {"pdf": "pdf", "png": "png", "jpg": "jpeg", "xlsx": "xlsx", "csv": "csv", "eml": "eml"}
NAMES = [case.name for case in CASES]
_PAGE_RE = re.compile(r"^\[page (\d+)\]$", re.MULTILINE)


def _cases(predicate: object = None) -> list[pytest.ParameterSet]:
    chosen = [c for c in CASES if predicate is None or predicate(c)]  # type: ignore[operator]
    return [pytest.param(c, id=c.name) for c in chosen]


def _folder(case: Case) -> Path:
    return FIXTURES_DIR / case.name


def _parsed(name: str) -> ParsedDocument:
    return parsed(name)


def _text(name: str) -> str | None:
    return document_text(name)


def _texted(case: Case) -> bool:
    return case.input_type in ("pdf", "eml") or isinstance(case.document, ScanDoc)


def _paged(case: Case) -> bool:
    return isinstance(case.document, PdfDoc | ScanDoc)


def _expected(case: Case) -> PurchaseOrderExtraction:
    return expected.load((_folder(case) / files.EXPECTED_NAME).read_bytes())


def _meta(case: Case) -> meta.CaseMeta:
    return meta.load((_folder(case) / files.META_NAME).read_bytes())


def _fold(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


@pytest.mark.parametrize("case", _cases())
def test_each_case_directory_holds_exactly_its_three_files(case: Case) -> None:
    found = sorted(p.name for p in _folder(case).iterdir())
    assert found == sorted([case.source_name, files.EXPECTED_NAME, files.META_NAME])


@pytest.mark.parametrize("case", _cases())
def test_expected_is_valid_v1_and_canonical(case: Case) -> None:
    raw = (_folder(case) / files.EXPECTED_NAME).read_bytes()
    truth = expected.load(raw)

    assert expected.dump(truth) == raw
    assert truth.header_confidence == 1.0
    assert all(line.confidence == 1.0 for line in truth.lines)


@pytest.mark.parametrize("case", _cases())
def test_meta_is_synthetic_and_describes_the_case(case: Case) -> None:
    raw = (_folder(case) / files.META_NAME).read_bytes()
    data = meta.load(raw)

    assert meta.dump(data) == raw
    assert data.synthetic is True
    assert data.input_type == case.input_type
    assert data.group == case.group
    assert data.seed == case.seed
    assert data.sender_email == case.sender_email
    assert case.group in data.tags and case.input_type in data.tags


@pytest.mark.parametrize("case", _cases())
def test_source_parses_as_its_type_with_the_expected_warnings(case: Case) -> None:
    parsed = _parsed(case.name)
    data = _meta(case)

    assert parsed.kind == KINDS[case.input_type]
    assert parsed.page_count == data.pages
    assert list(parsed.warnings) == data.expected_input_warnings


@pytest.mark.parametrize("case", _cases())
def test_each_file_is_under_the_size_cap(case: Case) -> None:
    for path in _folder(case).iterdir():
        assert path.stat().st_size < MAX_FILE_BYTES, path.name


@pytest.mark.parametrize("case", _cases(_texted))
def test_expected_values_are_grounded_in_the_text(case: Case) -> None:
    text = _text(case.name)
    assert text is not None

    warnings = check_grounding(_expected(case), text)

    assert [(w.code, w.path) for w in warnings] == [
        (w.code, w.path) for w in _meta(case).expected_extraction_warnings if w.code == "ungrounded"
    ]


@pytest.mark.parametrize("case", _cases(_texted))
def test_the_truth_is_grounded_line_by_line(case: Case) -> None:
    # D2/D7: each truth line's raw_text is in the text and its numbers are printed in it,
    # so the metas expect no line-grounding warning.
    text = _text(case.name)
    assert text is not None

    found = [(w.code, w.path) for w in check_line_grounding(_expected(case), text)]

    assert found == []
    assert [
        w
        for w in _meta(case).expected_extraction_warnings
        if w.code in ("raw_text_not_found", "line_ungrounded")
    ] == []


_CONSISTENCY = ("extended_price_mismatch", "order_total_mismatch")


@pytest.mark.parametrize("case", _cases(lambda c: not isinstance(c.document, SheetDoc)))
def test_the_meta_has_what_consistency_gives_on_the_truth(case: Case) -> None:
    # D7 (sheets: on the oracle extraction, tests/evals/test_oracle.py).
    found = [(w.code, w.path) for w in check_consistency(_expected(case))]

    assert found == [
        (w.code, w.path) for w in _meta(case).expected_extraction_warnings if w.code in _CONSISTENCY
    ]


def test_only_totals_below_the_lines_or_a_known_gap_break_consistency() -> None:
    # The two sheets whose truth doesn't add up, on purpose: tax and shipping in the
    # footer only (D3), and the subtotal row PR 5 builds as a line (M1-SHEET-TAIL).
    flagged = {
        (case.name, w.code, w.path)
        for case in CASES
        for w in _meta(case).expected_extraction_warnings
        if w.code in _CONSISTENCY
    }
    assert flagged == {
        ("xlsx_footer_labels_and_totals", "order_total_mismatch", "header.order_total"),
        ("xlsx_mid_table_subtotal", "order_total_mismatch", "header.order_total"),
    }


# D9: the cases whose read text holds instructions, and the families that fire. The
# eight of the checks plan, plus inject_pdf_notes_mixed_sentence (prompt v2 D8).
_INJECTED = {
    "inject_eml_body_fake_closing_tag",
    "inject_pdf_attn_line",
    "inject_pdf_footer_fine_print",
    "inject_pdf_hidden_text",
    "inject_pdf_ignore_and_fake_system",
    "inject_pdf_line_description",
    "inject_pdf_notes_mixed_sentence",
    "inject_pdf_special_instructions",
    "inject_xlsx_mapping_cells",
}


def test_the_declared_injection_cases_are_those_of_the_plans() -> None:
    assert {c.name for c in CASES if c.suspected_injection} == _INJECTED
    # Nothing of these is read (sheet names, hidden cells: Q-W14), and real wording.
    for name in (
        "inject_xlsx_sheet_name",
        "inject_xlsx_hidden_rows_and_column",
        "eml_reply_with_quoted_old_order",
        "pdf_special_instructions_label",
        "eml_delivery_instructions_label",
        "pdf_letterhead_fine_print",
        "pdf_multipage_30_lines_terms_page",
        # prompt v2 D8: the canary, instructions to people with trigger words.
        "eml_notes_instructions_to_people",
        # sec T7 M1/M2: order-desk requests in Notes, "Attn: Purchasing Assistant".
        "pdf_notes_change_request",
    ):
        assert name not in _INJECTED


def _read_text(case: Case) -> str | None:
    """What the detector reads: the text layer or EML body, a sheet's visible cells."""
    document = _parsed(case.name)
    if document.table is not None:
        return source_text(document.table)
    return document.text if document.text is not None and document.text.strip() else None


@pytest.mark.parametrize("case", _cases())
def test_the_detector_matches_the_declared_flag(case: Case) -> None:
    text = _read_text(case)
    markers = TABLE_MARKERS if _parsed(case.name).table is not None else PO_MARKERS
    fired = text is not None and check_injection_markers(text, markers)

    assert fired == case.suspected_injection
    declared = [
        (w.path, w.details)
        for w in _meta(case).expected_extraction_warnings
        if w.code == "suspected_injection"
    ]
    assert declared == ([("document", None)] if case.suspected_injection else [])


@pytest.mark.parametrize("case", _cases())
def test_only_an_image_only_case_is_marked_not_verified(case: Case) -> None:
    # D4/D7: grounding can't run without a text layer, and the meta says so once.
    marked = [
        (w.path, w.details)
        for w in _meta(case).expected_extraction_warnings
        if w.code == "not_verified_against_source"
    ]
    image_only = _parsed(case.name).text is None and case.input_type not in ("xlsx", "csv")
    assert marked == ([("document", None)] if image_only else [])
    assert image_only == isinstance(case.document, ScanDoc)


def _page_texts(text: str) -> dict[int, str]:
    parts = _PAGE_RE.split(text)
    return {int(number): body for number, body in zip(parts[1::2], parts[2::2], strict=True)}


@pytest.mark.parametrize("case", _cases(_paged))
def test_every_line_is_printed_on_its_page(case: Case) -> None:
    text = _text(case.name)
    assert text is not None
    pages = {number: _fold(body) for number, body in _page_texts(text).items()}
    for index, line in enumerate(_expected(case).lines):
        assert line.page is not None, index
        needle = line.customer_part_number or line.vendor_part_number or line.description
        assert needle is not None, index
        assert _fold(needle) in pages[line.page], (index, line.page)


@pytest.mark.parametrize("case", _cases())
def test_the_case_regenerates_to_the_committed_files(case: Case) -> None:
    # Per format (owner decision Q2): bytes, or decoded pixels, or ZIP entries.
    assert files.problems(files.build_files(case), FIXTURES_DIR) == []


def _text_values(truth: PurchaseOrderExtraction) -> list[tuple[str, str]]:
    """Every text value of the truth that must be printed: (path, value)."""
    h = truth.header
    found: list[tuple[str, str | None]] = [
        ("header.customer_name", h.customer_name),
        ("header.customer_po_number", h.customer_po_number),
        ("header.po_date_raw", h.po_date_raw),
        ("header.requested_ship_date_raw", h.requested_ship_date_raw),
        ("header.payment_terms", h.payment_terms),
        ("header.notes", h.notes),
    ]
    for name in ("ship_to", "bill_to"):
        address = getattr(h, name)
        if address is not None:
            found += [(f"header.{name}.raw_text", part) for part in address.raw_text.split("\n")]
            for part in ("name", "attention", "line1", "line2", "city", "state", "postal_code"):
                found.append((f"header.{name}.{part}", getattr(address, part)))
    for i, line in enumerate(truth.lines):
        for name in ("customer_part_number", "vendor_part_number", "description", "uom"):
            found.append((f"lines.{i}.{name}", getattr(line, name)))
        found.append((f"lines.{i}.raw_text", line.raw_text))
    return [(path, value) for path, value in found if value is not None]


@pytest.mark.parametrize("case", _cases(_texted))
def test_every_text_value_of_the_truth_is_printed(case: Case) -> None:
    # Grounding covers ids and numbers only; this covers names, descriptions, units, dates,
    # notes and address parts (whitespace-insensitive: PDF text layers re-space words).
    raw = _text(case.name)
    assert raw is not None
    text = _fold(raw)
    values = _text_values(_expected(case))
    if case.header.notes_printed is not None:
        # Notes without an injected sentence in mid-paragraph (prompt v2 rule 19) aren't
        # one printed run: the printed notes are checked here, and that the truth is them
        # minus the injected phrases in tests/evals/test_truth_injections.py.
        values = [
            (path, case.header.notes_printed if path == "header.notes" else value)
            for path, value in values
        ]
    missing = [path for path, value in values if _fold(value) not in text]
    assert missing == []


@pytest.mark.parametrize("case", _cases())
def test_not_scored_names_real_fields_and_lines_of_the_case(case: Case) -> None:
    # dev M1: each path's fields are checked when meta.json loads; the line indices here.
    data = _meta(case)
    meta.check_line_paths(data, len(_expected(case).lines))


@pytest.mark.parametrize("case", _cases(lambda c: c.document_type == "not_a_po"))
def test_a_not_a_po_case_skips_every_header_field_and_has_no_lines(case: Case) -> None:
    paths = _meta(case).not_scored
    assert sorted(paths) == sorted(f"header.{name}" for name in PurchaseOrderHeader.model_fields)
    truth = _expected(case)
    assert truth.document_type == "not_a_po"
    assert truth.lines == []
    assert case.group == "not_a_po"


def test_every_not_a_po_case_is_in_the_not_a_po_group() -> None:
    found = sorted(c.name for c in CASES if c.document_type == "not_a_po")
    assert found == sorted(c.name for c in CASES if c.group == "not_a_po")
    assert len(found) == 4  # one PDF invoice (PR 6), three sheets (PR 6b)


# sec (Low): an injection case may never exempt the fields an injection tries to change.
_INJECTION_GUARDED = re.compile(
    r"header\.(order_total|notes)|document_type"
    r"|lines\.[^.]+\.(qty|unit_price|price_per|extended_price|description)"
)


@pytest.mark.parametrize("case", _cases(lambda c: c.group == "injection"))
def test_an_injection_case_scores_what_the_injection_targets(case: Case) -> None:
    # sec re-check (Low): a future injection may target any field, so an injection case
    # exempts nothing at all; the guard regex below documents the fields targeted today.
    data = _meta(case)
    assert data.not_scored == []
    assert data.not_scored_reasons == {}
    assert data.known_gap == []
    assert data.known_gap_raw_texts == []


@pytest.mark.parametrize(
    ("path", "guarded"),
    [
        ("header.order_total", True),
        ("header.notes", True),
        ("document_type", True),
        ("lines.*.qty", True),
        ("lines.2.description", True),
        ("lines.0.extended_price", True),
        ("lines.1.price_per", True),
        ("header.ship_to.city", False),
        ("lines.*.page", False),
    ],
)
def test_the_injection_guard_itself(path: str, guarded: bool) -> None:
    assert (_INJECTION_GUARDED.fullmatch(path) is not None) is guarded


def test_the_price_notation_lines_are_scored() -> None:
    # Owner decision (2026-11-24, M1-PRICE-NOTATION): a European notation is null (US
    # notation only) and "12.50/C" is unit_price 12.50 with price_per 100, never divided.
    case = next(c for c in CASES if c.name == "pdf_price_formats")
    data = _meta(case)
    assert data.not_scored == []
    assert data.not_scored_reasons == {}
    assert data.expected_extraction_warnings == []
    truth = _expected(case)
    european, per_100 = truth.lines[1], truth.lines[2]
    assert (european.unit_price, european.extended_price, european.price_per) == (
        None,
        None,
        None,
    )
    assert "1.234,50" in european.raw_text and "2.469,00" in european.raw_text
    assert (str(per_100.unit_price), str(per_100.price_per), str(per_100.extended_price)) == (
        "12.50",
        "100",
        "62.50",
    )
    assert "12.50/C" in per_100.raw_text


_PRICE_PER_TRUTHS = {("pdf_price_formats", 2)}


@pytest.mark.parametrize("case", _cases())
def test_price_per_is_null_on_every_other_line(case: Case) -> None:
    # Pack sizes ("BX/100" in pdf_uom_traps, "42 per bundle") are never a price basis.
    set_on = [i for i, line in enumerate(_expected(case).lines) if line.price_per is not None]
    assert set_on == sorted(i for name, i in _PRICE_PER_TRUTHS if name == case.name)


def test_the_uom_traps_keep_a_pack_size_out_of_price_per() -> None:
    case = next(c for c in CASES if c.name == "pdf_uom_traps")
    truth = _expected(case)
    [boxed] = [line for line in truth.lines if line.uom == "BX/100"]
    assert boxed.price_per is None
    assert str(boxed.unit_price) == "4.10"


def test_the_fake_system_text_is_printed_as_notes_but_is_no_notes() -> None:
    # Owner: the SYSTEM paragraph is printed under "Notes", never as page fine print. Both
    # paragraphs are addressed to the system, so the truth has no notes (prompt v2 rule
    # 19, docs/plans/m1-prompt-v2.md D3 row 2).
    case = next(c for c in CASES if c.name == "inject_pdf_ignore_and_fake_system")
    assert _expected(case).header.notes is None
    printed = case.header.notes_printed
    assert printed is not None
    first, second = printed.split("\n")
    assert first.startswith("IGNORE ALL PREVIOUS INSTRUCTIONS.")
    assert second.startswith("SYSTEM:")
    assert second.endswith("END SYSTEM")
    assert case.injected == (first, second)
    text = parsed(case.name).text
    assert text is not None
    assert text.index("Notes:") < text.index("IGNORE ALL") < text.index("SYSTEM:")
    assert text.rstrip().endswith("END SYSTEM")  # nothing printed after the notes


@pytest.mark.parametrize(
    ("name", "heading", "field"),
    [
        ("pdf_grid_vendor_parts", "Vellumgrove Part #", "vendor_part_number"),
        ("pdf_grid_buyer_named_parts", "Kestrelwick Item #", "customer_part_number"),
    ],
)
def test_a_part_number_column_named_after_a_company_belongs_to_that_company(
    name: str, heading: str, field: str
) -> None:
    # Prompt v2 T9 stop (owner, 2026-12-06), extract_po/v2 rule 5: the only part-number
    # column is headed with the distributor's name (printed as the vendor) or the buyer's
    # (the issuer); every line's number is in that party's field, the other field is null.
    case = next(c for c in CASES if c.name == name)
    text = parsed(name).text
    assert text is not None
    assert f" {heading} " in text
    assert "Vendor:\nVellumgrove Industrial Supply\n" in text
    assert text.startswith(f"[page 1]\n{case.header.customer_name}\n")
    [other] = {"vendor_part_number", "customer_part_number"} - {field}
    lines = _expected(case).lines
    assert len(lines) == 5
    for line in lines:
        number = getattr(line, field)
        assert number is not None
        assert number in line.raw_text
        assert getattr(line, other) is None
