"""Scoring rules (M1 PR 7, ADR 0015): normalization, one field, one case, the metrics."""

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.extraction.schema import PurchaseOrderLine
from evals import scoring
from evals.scoring import compare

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
