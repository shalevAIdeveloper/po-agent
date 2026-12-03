"""(2) Arithmetic consistency (docs/plans/m1-extraction-checks.md D3): qty x unit_price
gives extended_price (per price_per), and the lines add up to order_total."""

import ast
import inspect
from typing import Any

import pytest

from app.extraction import checks
from app.extraction.checks import check_consistency
from app.extraction.schema import PurchaseOrderExtraction
from tests.extraction.test_schema import a_document, a_line


def line(qty: str | None, price: str | None, ext: str | None, **overrides: Any) -> dict[str, Any]:
    return a_line(qty=qty, unit_price=price, extended_price=ext, **overrides)


def check(
    *lines: dict[str, Any], total: str | None = None, **document: Any
) -> list[tuple[str, str]]:
    data = a_document(lines=list(lines), **document)
    data["header"]["order_total"] = total
    extraction = PurchaseOrderExtraction.model_validate(data)
    found = check_consistency(extraction)
    assert all(w.details is None for w in found)
    return [(w.code, w.path) for w in found]


MISMATCH = ("extended_price_mismatch", "lines.0.extended_price")
TOTAL = ("order_total_mismatch", "header.order_total")


def test_a_consistent_line_passes() -> None:
    assert check(line("12", "1234.50", "14814.00")) == []


def test_an_inconsistent_line_is_flagged_and_nothing_changes() -> None:
    data = line("12", "1234.50", "14000.00")
    assert check(data) == [MISMATCH]
    assert data["extended_price"] == "14000.00"


def test_a_price_per_hundred_line_passes_and_flags_without_its_basis() -> None:
    # "12.50/C": 500 x 12.50 / 100 = 62.50.
    assert check(line("500", "12.50", "62.50", price_per="100")) == []
    assert check(line("500", "12.50", "62.50")) == [MISMATCH]


@pytest.mark.parametrize(
    ("qty", "price", "ext"),
    [
        ("3", "0.335", "1.01"),  # 1.005 rounded half-up
        ("3", "0.335", "1.00"),  # truncated
        ("1", "0.125", "0.12"),  # half-even
        ("7", "1.4286", "10.00"),  # 10.0002
        ("2", "5", "10"),  # whole units, exact (the one-unit tolerance: test below)
    ],
)
def test_rounding_within_one_unit_of_the_last_printed_place_passes(
    qty: str, price: str, ext: str
) -> None:
    assert check(line(qty, price, ext)) == []


@pytest.mark.parametrize(
    ("qty", "price", "ext"),
    [
        ("3", "0.335", "1.03"),  # 2 cents
        ("1", "10.00", "10.02"),
        ("2", "5", "12"),
    ],
)
def test_two_units_off_is_flagged(qty: str, price: str, ext: str) -> None:
    assert check(line(qty, price, ext)) == [MISMATCH]


def test_the_tolerance_is_inclusive() -> None:
    assert check(line("1", "10.00", "10.01")) == []
    assert check(line("1", "10.00", "9.99")) == []


def test_the_tolerance_is_at_least_a_cent() -> None:
    # extended_price printed with 3 decimals: still one cent of tolerance.
    assert check(line("1", "10.000", "10.010")) == []
    assert check(line("1", "10.000", "10.011")) == [MISMATCH]


def test_the_tolerance_scales_with_price_per() -> None:
    # 1000 x 0.0127 / 1000 vs 0.02: 12.7 vs 20 at the basis, tolerance 0.01 x 1000 = 10.
    assert check(line("1000", "0.0127", "0.02", price_per="1000")) == []
    assert check(line("1000", "0.0127", "0.03", price_per="1000")) == [MISMATCH]


def test_a_credit_line_is_signed() -> None:
    assert check(line("1", "-14.35", "-14.35")) == []
    assert check(line("1", "-14.35", "14.35")) == [MISMATCH]


@pytest.mark.parametrize(
    ("qty", "price", "ext"),
    [(None, "1.00", "5.00"), ("5", None, "5.00"), ("5", "1.00", None), (None, None, None)],
)
def test_a_missing_value_skips_the_line(
    qty: str | None, price: str | None, ext: str | None
) -> None:
    assert check(line(qty, price, ext)) == []


def test_the_lines_add_up_to_the_total_with_a_charge_line() -> None:
    freight = line(None, None, "25.00", line_type="charge")
    note = line(None, None, None, line_type="comment")
    assert check(line("2", "10.00", "20.00"), freight, note, total="45.00") == []
    assert check(line("2", "10.00", "20.00"), freight, note, total="45.01") == []
    assert check(line("2", "10.00", "20.00"), freight, note, total="45.02") == [TOTAL]


def test_a_comment_line_amount_is_not_summed() -> None:
    note = line(None, None, "99.00", line_type="comment")
    assert check(line("2", "10.00", "20.00"), note, total="20.00") == []


def test_tax_printed_only_in_the_totals_block_is_flagged() -> None:
    assert check(line("2", "10.00", "20.00"), total="21.65") == [TOTAL]


def test_the_total_is_skipped_when_a_line_amount_is_missing() -> None:
    assert check(line("2", "10.00", "20.00"), line("1", "5.00", None), total="999.00") == []


def test_the_total_is_skipped_without_a_total_or_lines() -> None:
    assert check(line("2", "10.00", "20.00")) == []
    assert check(line(None, None, None, line_type="comment"), total="5.00") == []


def test_signed_lines_add_up() -> None:
    assert check(line("1", "77.00", "77.00"), line("1", "-14.35", "-14.35"), total="62.65") == []


def test_line_and_total_warnings_come_in_order() -> None:
    assert check(
        line("1", "1.00", "2.00"), line("1", "1.00", "1.00"), line("2", "1.00", "3.00"), total="9"
    ) == [
        MISMATCH,
        ("extended_price_mismatch", "lines.2.extended_price"),
        TOTAL,
    ]


def test_not_a_po_is_never_checked() -> None:
    assert check(total="5.00", document_type="not_a_po") == []


@pytest.mark.parametrize(
    "huge",
    [
        "9" * 41,
        "0." + "0" * 45 + "1",
        "1" + "0" * 40,
    ],
)
def test_values_out_of_range_are_skipped_without_raising(huge: str) -> None:
    assert check(line(huge, "1.00", "1.00")) == []
    assert check(line("1", "1.00", huge)) == []
    assert check(line("1", "1.00", "1.00"), total=huge) == []
    assert check(line("1", huge, "1.00"), line("1", "1.00", "1.00"), total="2.00") == []


def test_the_largest_values_in_range_are_exact() -> None:
    big = "9" * 40
    tiny = "0." + "0" * 39 + "1"
    assert check(line(big, big, "1")) == [MISMATCH]
    assert check(line(tiny, tiny, "0.00")) == []
    assert check(line("1", tiny, tiny), total=tiny) == []


def test_no_float_anywhere_in_the_checks() -> None:
    tree = ast.parse(inspect.getsource(checks))
    for node in ast.walk(tree):
        assert not (isinstance(node, ast.Name) and node.id == "float"), node.lineno
        assert not (isinstance(node, ast.Constant) and isinstance(node.value, float)), node.lineno


def test_whole_unit_printing_allows_one_unit_not_a_cent() -> None:
    # extended_price printed "10" (exponent 0): tolerance is one unit, so 9.90 passes...
    assert check(line("3", "3.30", "10")) == []
    # ...and 1.10 off is still flagged.
    assert check(line("3", "3.30", "11")) == [MISMATCH]
