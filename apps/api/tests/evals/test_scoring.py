"""Scoring rules (M1 PR 7, ADR 0015): normalization, one field, one case, the metrics."""

from datetime import date
from decimal import Decimal
from fractions import Fraction

import pytest
from pydantic import ValidationError

from app.extraction.schema import PurchaseOrderExtraction, PurchaseOrderLine
from evals import scoring
from evals.align import Alignment, by_position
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
    outcomes = {r.outcome for r in results if r.section != "document_type"}
    assert outcomes == {"missed", "correct_null"}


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


def test_field_results_never_show_values_in_a_repr() -> None:
    truth = builders.extraction(notes="SECRET-NOTE-VALUE")
    results, _ = _score(truth, truth)
    assert "SECRET-NOTE-VALUE" not in repr(results)
