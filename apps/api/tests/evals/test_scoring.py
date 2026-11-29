"""Scoring rules (M1 PR 7, ADR 0015): normalization, one field, one case, the metrics."""

from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest
from pydantic import ValidationError

from app.extraction.grounding import ExtractionWarning, WarningDetails
from app.extraction.schema import PurchaseOrderExtraction, PurchaseOrderLine
from app.extraction.structured_call import RecordedCall
from evals import scoring
from evals.align import Alignment, by_position
from evals.generate.meta import CaseMeta
from evals.scoring import NotScored, compare
from tests.evals import builders

# --- T1: normalization and one-field compare ---------------------------------------------


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [
        ("10.00", "10.004", "correct"),
        ("10.00", "10.006", "wrong"),
        ("10.00", "10.005", "correct"),  # the boundary is inclusive
        ("10.00", "9.995", "correct"),
        ("10.00", "9.9949", "wrong"),
        ("-5.00", "-5.004", "correct"),
    ],
)
def test_unit_price_is_correct_within_half_a_cent(
    expected: str, predicted: str, outcome: str
) -> None:
    assert compare("price", Decimal(expected), Decimal(predicted)) == outcome


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [
        ("1234.50", "1234.51", "correct"),
        ("1234.50", "1234.49", "correct"),
        ("1234.50", "1234.511", "wrong"),
        ("1234.50", "1234.52", "wrong"),
    ],
)
def test_totals_are_correct_within_a_cent(expected: str, predicted: str, outcome: str) -> None:
    assert compare("total", Decimal(expected), Decimal(predicted)) == outcome


def test_order_total_and_extended_price_use_the_total_tolerance() -> None:
    assert scoring.HEADER_KINDS["order_total"] == "total"
    assert scoring.LINE_KINDS["extended_price"] == "total"
    assert scoring.LINE_KINDS["unit_price"] == "price"


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [
        (Decimal("12"), Decimal("12.5"), "wrong"),
        (Decimal("12"), Decimal("12.0"), "correct"),
        (Decimal("12"), Decimal("12.001"), "wrong"),
        (Decimal("100"), Decimal("100"), "correct"),
        (3, 3, "correct"),
        (3, 4, "wrong"),
    ],
)
def test_quantities_and_counts_are_exact_by_value(
    expected: Decimal | int, predicted: Decimal | int, outcome: str
) -> None:
    assert compare("number", expected, predicted) == outcome


def test_qty_price_per_line_no_and_page_are_exact() -> None:
    for name in ("qty", "price_per", "line_no", "page"):
        assert scoring.LINE_KINDS[name] == "number", name


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [
        ("AB-12", "ab-12", "wrong"),
        ("AB-12", " AB-12 ", "correct"),
        ("AB-12", "AB12", "wrong"),
        ("AB-12", "AB 12", "wrong"),
        ("4500012345", "4500012345\n", "correct"),
    ],
)
def test_part_and_po_numbers_are_exact_after_trimming(
    expected: str, predicted: str, outcome: str
) -> None:
    assert compare("exact", expected, predicted) == outcome
    for name in ("customer_part_number", "vendor_part_number"):
        assert scoring.LINE_KINDS[name] == "exact"
    assert scoring.HEADER_KINDS["customer_po_number"] == "exact"


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [
        ("Cable ties, 8 in, black", "CABLE TIES 8 IN BLACK", "correct"),
        ("Cable ties, 8 in, black", "cable  ties,\n8 in,  black.", "correct"),
        ("Hex bolt 3/8-16", "hex bolt 3 8 16", "correct"),
        ("Cable ties, 8 in, black", "Cable ties, 8 in, white", "wrong"),
        ("Cable ties", "Cableties", "wrong"),
    ],
)
def test_descriptions_fold_case_punctuation_and_whitespace(
    expected: str, predicted: str, outcome: str
) -> None:
    assert scoring.LINE_KINDS["description"] == "folded"
    assert compare("folded", expected, predicted) == outcome


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [
        ("Net 30", "NET 30", "correct"),
        ("Net 30", "Net  30", "correct"),
        ("Net 30", "Net, 30", "wrong"),  # case-insensitive, not punctuation-folded
        ("Call before\ndelivery", "call before delivery", "correct"),
    ],
)
def test_names_terms_notes_and_raw_dates_fold_case_and_whitespace(
    expected: str, predicted: str, outcome: str
) -> None:
    assert compare("text", expected, predicted) == outcome
    for name in ("customer_name", "po_date_raw", "requested_ship_date_raw", "payment_terms"):
        assert scoring.HEADER_KINDS[name] == "text", name
    assert scoring.HEADER_KINDS["notes"] == "text"
    assert scoring.ADDRESS_KINDS["city"] == "text"
    assert scoring.ADDRESS_KINDS["raw_text"] == "folded"


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [("CS", "cs", "correct"), ("CS", " Cs ", "correct"), ("CS", "CASE", "wrong")],
)
def test_uom_is_upper_cased_as_written(expected: str, predicted: str, outcome: str) -> None:
    assert scoring.LINE_KINDS["uom"] == "uom"
    assert compare("uom", expected, predicted) == outcome


@pytest.mark.parametrize(
    ("expected", "predicted", "outcome"),
    [("USD", "USD", "correct"), ("USD", "usd", "wrong"), ("product", "Product", "wrong")],
)
def test_codes_are_exact(expected: str, predicted: str, outcome: str) -> None:
    assert compare("code", expected, predicted) == outcome
    assert scoring.HEADER_KINDS["currency"] == "code"
    assert scoring.LINE_KINDS["line_type"] == "code"


def test_dates_compare_as_iso_dates() -> None:
    assert compare("date", date(2026, 3, 4), date(2026, 3, 4)) == "correct"
    assert compare("date", date(2026, 3, 4), date(2026, 4, 3)) == "wrong"
    assert scoring.HEADER_KINDS["po_date"] == "date"


@pytest.mark.parametrize("kind", ["text", "folded", "exact", "uom", "code", "date", "number"])
def test_null_equals_only_null(kind: scoring.Kind) -> None:
    value: scoring.Value = date(2026, 1, 1) if kind == "date" else "X"
    if kind == "number":
        value = Decimal("1")
    assert compare(kind, None, None) == "correct_null"
    assert compare(kind, None, value) == "invented"
    assert compare(kind, value, None) == "missed"


def test_a_value_of_the_wrong_type_is_wrong_never_an_error() -> None:
    assert compare("price", Decimal("1"), "1") == "wrong"
    assert compare("text", "1", Decimal("1")) == "wrong"
    assert compare("date", date(2026, 1, 1), "2026-01-01") == "wrong"
    assert compare("number", 1, True) == "wrong"


def test_an_empty_string_never_reaches_scoring() -> None:
    # The schema refuses "" and blank text, so "absent" is always null when scored.
    line = {
        "raw_text": "1 AB-12 Widget 2 EA",
        "line_no": 1,
        "line_type": "product",
        "customer_part_number": "",
        "vendor_part_number": None,
        "description": None,
        "qty": None,
        "uom": None,
        "unit_price": None,
        "price_per": None,
        "extended_price": None,
        "page": None,
        "confidence": 0.9,
    }
    with pytest.raises(ValidationError):
        PurchaseOrderLine.model_validate(line)
    with pytest.raises(ValidationError):
        PurchaseOrderLine.model_validate({**line, "customer_part_number": "   "})


def test_every_scored_field_is_a_schema_field() -> None:
    from app.extraction.schema import Address, PurchaseOrderHeader

    header = set(PurchaseOrderHeader.model_fields)
    assert set(scoring.HEADER_KINDS) | set(scoring.ADDRESS_FIELDS) == header
    assert set(scoring.ADDRESS_KINDS) == set(Address.model_fields)
    assert set(scoring.LINE_KINDS) == set(PurchaseOrderLine.model_fields) - {
        "raw_text",
        "confidence",
    }


# --- T2: one case: header, addresses, lines given pairs, not_scored ------------------------


def _score(
    expected: PurchaseOrderExtraction,
    predicted: PurchaseOrderExtraction | None,
    alignment: Alignment | None = None,
    not_scored: list[str] | None = None,
) -> tuple[list[scoring.FieldResult], scoring.Counts]:
    if alignment is None:
        predicted_count = 0 if predicted is None else len(predicted.lines)
        alignment = by_position(len(expected.lines), predicted_count)
    results = scoring.score_fields(expected, predicted, alignment, NotScored(not_scored or []))
    return results, scoring.count(results, alignment, len(expected.lines))


def test_a_perfect_prediction_is_100_percent_on_every_metric() -> None:
    truth = builders.extraction()
    _, counts = _score(truth, truth.model_copy(deep=True))

    assert counts.header_accuracy == 1
    assert counts.line_field_accuracy == 1
    assert counts.document_type_accuracy == 1
    assert counts.line_precision() == counts.line_recall == counts.line_f1() == 1
    assert counts.invented == 0
    assert counts.invented_rate == 0
    assert counts.correct_null_rate == 1
    assert counts.header_scored == builders.HEADER_SCORED
    assert counts.line_scored == 3 * builders.LINE_SCORED
    assert counts.null_truth == builders.HEADER_NULL + 3 * builders.LINE_NULL


def test_one_invented_header_field_is_counted_against_the_null_truths() -> None:
    truth = builders.extraction()
    predicted = builders.extraction(notes="Leave at the side door")

    results, counts = _score(truth, predicted)

    assert counts.invented == 1
    assert counts.invented_rate == Fraction(1, builders.HEADER_NULL + 3 * builders.LINE_NULL)
    assert [r.path for r in results if r.outcome == "invented"] == ["header.notes"]
    # correct_null is never part of the accuracy: header accuracy is still 100 %.
    assert counts.header_accuracy == 1


def test_correct_null_is_reported_apart_from_the_accuracy() -> None:
    truth = builders.extraction()
    predicted = builders.extraction(customer_name=None)

    _, counts = _score(truth, predicted)

    assert counts.header_accuracy == Fraction(builders.HEADER_SCORED - 1, builders.HEADER_SCORED)
    assert counts.correct_null == builders.HEADER_NULL + 3 * builders.LINE_NULL
    assert counts.header_scored == builders.HEADER_SCORED  # null truths never in it


def test_wrong_and_missed_fields_lower_the_accuracy() -> None:
    truth = builders.extraction()
    predicted = builders.extraction(
        [builders.line(1, qty="3"), builders.line(2, uom=None), builders.line(3)]
    )

    results, counts = _score(truth, predicted)

    outcomes = {r.path: r.outcome for r in results if r.outcome not in ("correct", "correct_null")}
    assert outcomes == {"lines.0.qty": "wrong", "lines.1.uom": "missed"}
    scored = 3 * builders.LINE_SCORED
    assert counts.line_field_accuracy == Fraction(scored - 2, scored)


def test_an_address_is_scored_part_by_part_and_a_null_address_counts_each_part() -> None:
    truth = builders.extraction()
    other = {**builders.ADDRESS, "city": "Millbrooke"}
    predicted = builders.extraction(ship_to=other, bill_to=builders.ADDRESS)

    results, _ = _score(truth, predicted)

    by_path = {r.path: r.outcome for r in results}
    assert by_path["header.ship_to.city"] == "wrong"
    assert by_path["header.ship_to.name"] == "correct"
    # bill_to is null in the truth: each non-null predicted part is invented.
    invented = sorted(r.path for r in results if r.outcome == "invented")
    assert invented == sorted(
        f"header.bill_to.{part}" for part, value in builders.ADDRESS.items() if value is not None
    )

    _, counts = _score(truth, builders.extraction(ship_to=None))
    assert counts.header_scored - counts.header_correct == 6  # every ship_to part missed


@pytest.mark.parametrize(
    ("not_scored", "skipped"),
    [
        (["header.ship_to"], {f"header.ship_to.{p}" for p in scoring.ADDRESS_KINDS}),
        (["header.ship_to.city"], {"header.ship_to.city"}),
        (["header.notes"], {"header.notes"}),
        (["lines.2.qty"], {"lines.2.qty"}),
        (["lines.*.page"], {"lines.0.page", "lines.1.page", "lines.2.page"}),
    ],
)
def test_not_scored_paths_are_never_scored(not_scored: list[str], skipped: set[str]) -> None:
    truth = builders.extraction()
    garbage = builders.extraction(
        [builders.line(n, qty="999", page=9) for n in (1, 2, 3)],
        ship_to={**builders.ADDRESS, "city": "Elsewhere", "name": "Someone"},
        notes="anything",
    )
    all_paths = {r.path for r in _score(truth, garbage)[0]}

    results, _ = _score(truth, garbage, not_scored=not_scored)

    assert {r.path for r in results} == all_paths - skipped
    assert skipped <= all_paths


def test_not_scored_never_skips_a_neighbouring_path() -> None:
    skip = NotScored(["header.ship_to", "lines.1.qty", "lines.*.page"])
    assert skip.skips("header.ship_to.city")
    assert not skip.skips("header.ship_to_extra")
    assert not skip.skips("header.bill_to.city")
    assert skip.skips("lines.1.qty")
    assert not skip.skips("lines.10.qty")
    assert not skip.skips("lines.1.qty_extra")
    assert skip.skips("lines.7.page")
    assert not skip.skips("header.page")


_EVERY_HEADER_FIELD = [
    f"header.{name}" for name in (*scoring.HEADER_KINDS, *scoring.ADDRESS_FIELDS)
]


def test_a_not_a_po_case_scores_document_type_only() -> None:
    truth = builders.extraction([], document_type="not_a_po")
    predicted = builders.extraction([], document_type="not_a_po", customer_name="Other")

    results, counts = _score(truth, predicted, not_scored=_EVERY_HEADER_FIELD)

    assert [r.path for r in results] == ["document_type"]
    assert counts.document_type_accuracy == 1
    assert counts.header_accuracy is None  # nothing to score
    assert counts.invented == 0

    _, counts = _score(truth, builders.extraction([builders.line(1)]), None, _EVERY_HEADER_FIELD)
    assert counts.document_type_accuracy == 0
    assert counts.lines_extra == 1  # the line a not-a-PO must not have


def test_a_failed_extraction_misses_everything() -> None:
    truth = builders.extraction()

    results, counts = _score(truth, None)

    assert counts.document_type_accuracy == 0
    assert counts.header_correct == counts.line_correct == 0
    assert counts.header_scored == builders.HEADER_SCORED
    assert counts.line_scored == 3 * builders.LINE_SCORED
    assert counts.lines_matched == 0
    assert counts.line_recall == 0
    assert counts.invented == 0
    # dev L2: a failure never earns a correct null; the null truths are not compared, but
    # still counted, so the invented-rate denominator comes from the truth only.
    outcomes = {r.outcome for r in results if r.section != "document_type"}
    assert outcomes == {"missed", "not_compared"}
    assert counts.correct_null == 0
    assert counts.correct_null_rate == 0
    assert counts.null_truth == builders.HEADER_NULL + 3 * builders.LINE_NULL


def test_a_missed_line_counts_each_of_its_non_null_fields_as_missed() -> None:
    truth = builders.extraction()
    predicted = builders.extraction([builders.line(1), builders.line(3)])
    alignment = Alignment(pairs=((0, 0), (2, 1)), missed=(1,), extra=())

    results, counts = _score(truth, predicted, alignment)

    missed = sorted(r.path for r in results if r.outcome == "missed")
    assert len(missed) == builders.LINE_SCORED
    assert all(p.startswith("lines.1.") for p in missed)
    assert counts.line_field_accuracy == Fraction(2, 3)
    assert counts.line_recall == Fraction(2, 3)
    assert counts.line_precision() == 1
    # The missed line's null truths are not compared: never correct nulls.
    unmatched = {r.path: r.outcome for r in results if r.path.startswith("lines.1.")}
    assert unmatched["lines.1.price_per"] == "not_compared"
    assert unmatched["lines.1.vendor_part_number"] == "not_compared"
    assert counts.correct_null == builders.HEADER_NULL + 2 * builders.LINE_NULL
    assert counts.null_truth == builders.HEADER_NULL + 3 * builders.LINE_NULL


def test_a_null_address_on_both_sides_is_still_compared() -> None:
    # A prediction exists and says "no bill_to": that is a real correct null.
    truth = builders.extraction()
    results, _ = _score(truth, truth.model_copy(deep=True))
    outcomes = {r.outcome for r in results if r.path.startswith("header.bill_to.")}
    assert outcomes == {"correct_null"}


def test_an_address_part_compares_case_insensitively() -> None:
    # S21: address parts are "text" (case-insensitive), not exact.
    truth = builders.extraction()
    shouted = {**builders.ADDRESS, "name": "FENWICK HOLLOW SUPPLY", "city": "millbrook"}
    results, _ = _score(truth, builders.extraction(ship_to=shouted))
    by_path = {r.path: r.outcome for r in results}
    assert by_path["header.ship_to.name"] == "correct"
    assert by_path["header.ship_to.city"] == "correct"


def test_field_results_never_show_values_in_a_repr() -> None:
    truth = builders.extraction(notes="SECRET-NOTE-VALUE")
    results, _ = _score(truth, truth)
    assert "SECRET-NOTE-VALUE" not in repr(results)


# --- T4: a case end to end, the run, per tag, warnings, grounding, cost ---------------------


def _case(
    name: str = "case_a",
    *,
    truth: PurchaseOrderExtraction | None = None,
    predicted: PurchaseOrderExtraction | None = None,
    meta: CaseMeta | None = None,
    warnings: tuple[ExtractionWarning, ...] = (),
    input_warnings: tuple[str, ...] = (),
    source_text: str | None = None,
    failed: bool = False,
) -> scoring.CaseScore:
    truth = truth or builders.extraction()
    guess = None if failed else (predicted or truth.model_copy(deep=True))
    return scoring.score_case(
        name=name,
        private=False,
        meta=meta or builders.meta(),
        expected=truth,
        result=builders.result(guess, warnings=warnings),
        input_warnings=input_warnings,
        source_text=source_text,
    )


def test_score_case_aligns_scores_and_counts() -> None:
    truth = builders.extraction()
    guess = builders.extraction([builders.line(3), builders.line(1, qty="5"), builders.line(2)])

    case = _case(truth=truth, predicted=guess)

    assert case.alignment.pairs == ((0, 1), (1, 2), (2, 0))
    assert [f.path for f in case.fields if f.outcome == "wrong"] == ["lines.0.qty"]
    assert case.counts.cases == 1
    assert case.counts.failed == 0
    assert case.status == "extracted"


def test_score_case_takes_known_gap_lines_out_and_honours_not_scored() -> None:
    gap_text = "Subtotal page 1 | 27120.7"
    meta = builders.meta(
        known_gap=["M1-SHEET-TAIL"],
        known_gap_raw_texts=[gap_text],
        not_scored=["lines.*.page"],
        not_scored_reasons={"lines.*.page": "a sheet has no pages"},
    )
    gap = builders.line(None, raw_text=gap_text, customer_part_number=None, description=None)
    guess = builders.extraction([builders.line(n, page=None) for n in (1, 2, 3)] + [gap])

    case = _case(predicted=guess, meta=meta)

    assert case.counts.lines_known_gap == 1
    assert case.counts.lines_extra == 0
    assert case.counts.line_field_accuracy == 1  # page not scored
    assert case.counts.line_f1() == 1


def test_a_failed_case_is_counted_as_failed_with_everything_missed() -> None:
    case = _case(failed=True)

    assert case.status == "failed"
    assert case.error_code == "llm_refusal"
    assert case.counts.failed == 1
    assert case.counts.line_recall == 0
    assert case.counts.raw_text_checked == 0


def test_per_tag_counts_sum_to_the_totals() -> None:
    a = _case("a", meta=builders.meta(tags=["clean_pdf", "pdf"]))
    b = _case(
        "b",
        predicted=builders.extraction(notes="made up"),
        meta=builders.meta(tags=["scan", "pdf"], group="scan"),
    )
    c = _case("c", failed=True, meta=builders.meta(tags=["sheet", "xlsx"], group="sheet"))

    run = scoring.aggregate([a, b, c])

    # group tags partition the cases: their counts add up to the totals.
    summed = scoring.Counts()
    for tag in ("clean_pdf", "scan", "sheet"):
        summed.add(run.by_tag[tag])
    assert summed == run.totals
    assert run.totals.cases == 3
    assert run.totals.invented == 1
    assert run.by_tag["pdf"].cases == 2
    assert run.by_tag["scan"].invented == 1
    assert list(run.by_tag) == sorted(run.by_tag)


def test_per_field_precision_and_recall() -> None:
    truth = builders.extraction()
    guess = builders.extraction(
        [builders.line(1, qty="9"), builders.line(2, qty=None), builders.line(3)],
        notes="made up",
    )

    run = scoring.aggregate([_case(truth=truth, predicted=guess)])

    qty = run.by_field["lines.qty"]
    assert qty == {
        "correct": 1,
        "wrong": 1,
        "missed": 1,
        "invented": 0,
        "correct_null": 0,
        "not_compared": 0,
    }
    assert scoring.field_precision(qty) == Fraction(1, 2)
    assert scoring.field_recall(qty) == Fraction(1, 3)
    notes = run.by_field["header.notes"]
    assert scoring.field_precision(notes) == 0
    assert scoring.field_recall(notes) is None  # no truth to recall
    assert "header.ship_to.city" in run.by_field


def _warning(
    code: str, rows: tuple[int, ...] = (), texts: tuple[str, ...] = ()
) -> ExtractionWarning:
    details = WarningDetails(rows=rows, texts=texts) if rows else None
    return ExtractionWarning(code=code, path="lines", details=details)  # type: ignore[arg-type]


def _meta_warning(
    code: str, rows: list[int] | None = None, texts: list[str] | None = None
) -> dict[str, object]:
    details = None
    if rows is not None:
        details = {
            "names": [],
            "rows": rows,
            "texts": texts or [],
            "hidden_rows": None,
            "hidden_columns": None,
            "count": None,
        }
    return {"code": code, "path": "lines", "details": details}


def _kw(field: str, value: int | None) -> dict[str, Any]:
    return {field: value}


@pytest.mark.parametrize(
    ("field", "meta_value", "found_value"),
    [("count", 1, 2), ("hidden_rows", 2, 3), ("hidden_columns", 1, None)],
)
def test_warning_counts_are_part_of_the_comparison(
    field: str, meta_value: int, found_value: int | None
) -> None:
    # S15: a table warning whose count differs is missing + unexpected, never matched.
    details: dict[str, object] = {
        "names": [],
        "rows": [],
        "texts": [],
        "hidden_rows": None,
        "hidden_columns": None,
        "count": None,
    }
    meta = builders.meta(
        expected_extraction_warnings=[
            {
                "code": "hidden_cells_ignored",
                "path": "table",
                "details": {**details, field: meta_value},
            }
        ]
    )
    found = ExtractionWarning(
        code="hidden_cells_ignored", path="table", details=WarningDetails(**_kw(field, found_value))
    )
    same = ExtractionWarning(
        code="hidden_cells_ignored", path="table", details=WarningDetails(**_kw(field, meta_value))
    )

    assert _case(meta=meta, warnings=(same,)).warnings.matched == 1
    case = _case(meta=meta, warnings=(found,))
    assert case.warnings.matched == 0
    assert len(case.warnings.missing) == len(case.warnings.unexpected) == 1


def test_warnings_are_compared_as_a_multiset_with_their_details() -> None:
    meta = builders.meta(
        expected_extraction_warnings=[
            _meta_warning("rows_skipped", [64], ["Total | 10.00"]),
            _meta_warning("ungrounded"),
            _meta_warning("ungrounded"),
        ]
    )
    found = (
        _warning("rows_skipped", (65,), ("Total | 10.00",)),  # other row: not the same
        _warning("ungrounded"),
        _warning("unparsed_value"),
    )

    case = _case(meta=meta, warnings=found)

    assert case.warnings.matched == 1
    assert [w[0] for w in case.warnings.missing] == ["rows_skipped", "ungrounded"]
    assert [w[0] for w in case.warnings.unexpected] == ["rows_skipped", "unparsed_value"]
    assert case.counts.warnings_matched == 1
    assert case.counts.warnings_missing == 2
    assert case.counts.warnings_unexpected == 2

    exact = _case(
        meta=meta,
        warnings=(
            _warning("rows_skipped", (64,), ("Total | 10.00",)),
            _warning("ungrounded"),
            _warning("ungrounded"),
        ),
    )
    assert exact.warnings.missing == exact.warnings.unexpected == ()
    assert exact.counts.warnings_matched == 3


def test_input_warnings_are_compared_with_the_meta_and_only_reported() -> None:
    meta = builders.meta(expected_input_warnings=["encoding_guessed"])

    case = _case(meta=meta, input_warnings=("hidden_html_text",))

    assert case.input_warnings.missing == ("encoding_guessed",)
    assert case.input_warnings.unexpected == ("hidden_html_text",)
    assert case.counts.input_warnings_missing == case.counts.input_warnings_unexpected == 1
    # Never part of the scored accuracy.
    assert case.counts.header_accuracy == 1


def test_raw_text_grounded_rate_checks_text_inputs_only() -> None:
    truth = builders.extraction()
    text = "\n".join(line.raw_text.upper().replace(" ", "  ") for line in truth.lines[:2])

    with_text = _case(truth=truth, source_text=text)
    image_only = _case(truth=truth, source_text=None)

    assert (with_text.counts.raw_text_grounded, with_text.counts.raw_text_checked) == (2, 3)
    assert with_text.counts.raw_text_grounded_rate == Fraction(2, 3)
    assert (image_only.counts.raw_text_grounded, image_only.counts.raw_text_checked) == (0, 0)
    assert image_only.counts.raw_text_grounded_rate is None
    run = scoring.aggregate([with_text, image_only])
    assert run.totals.raw_text_grounded_rate == Fraction(2, 3)  # the image case adds nothing


def test_cost_and_latency_are_summed_over_every_call() -> None:
    calls = (
        RecordedCall(
            purpose="extract", attempt=1, result=builders.llm_result(cost="0.012", latency_ms=900)
        ),
        RecordedCall(
            purpose="extract", attempt=2, result=builders.llm_result(cost=None, latency_ms=300)
        ),
    )
    case = scoring.score_case(
        name="a",
        private=False,
        meta=builders.meta(),
        expected=builders.extraction(),
        result=builders.result(builders.extraction(), calls=calls),
        input_warnings=(),
        source_text=None,
    )
    run = scoring.aggregate([case, case])

    assert case.counts.calls == 2
    assert case.counts.calls_unpriced == 1
    assert case.counts.latency_ms == 1200
    assert case.counts.cost_usd == Decimal("0.012")
    assert run.totals.cost_usd == Decimal("0.024")
    assert run.totals.latency_ms == 2400


def test_a_private_case_without_meta_is_scored_with_nothing_excluded() -> None:
    case = scoring.score_case(
        name="whatever",
        private=True,
        meta=None,
        expected=builders.extraction(),
        result=builders.result(builders.extraction()),
        input_warnings=(),
        source_text=None,
    )
    assert case.tags == ("private",)
    assert case.counts.header_accuracy == 1


def test_a_case_score_repr_holds_no_values() -> None:
    truth = builders.extraction(notes="SECRET-NOTE-VALUE")
    meta = builders.meta(
        expected_extraction_warnings=[_meta_warning("rows_skipped", [3], ["SECRET-ROW"])]
    )
    case = _case(truth=truth, meta=meta)
    assert "SECRET-NOTE-VALUE" not in repr(case)
    assert "SECRET-ROW" not in repr(case)
