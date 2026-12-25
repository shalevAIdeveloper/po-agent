"""(1) Per-line grounding (docs/plans/m1-extraction-checks.md D2): each line's qty and prices
are printed in its own raw_text, and the raw_text is in the document."""

import time
from typing import Any

import pytest

from app.extraction.checks import check_line_grounding
from app.extraction.grounding import ExtractionWarning
from app.extraction.schema import PurchaseOrderExtraction
from tests.extraction.test_schema import a_document, a_line

SOURCE = (
    "PO 4500012345\n"
    "1  00123-A  Widget, blue  12 CS  $1,234.50  14,814.00\n"
    "2  00124  Bolt  3 EA  0.25  0.75\n"
)
FIRST = "1  00123-A  Widget, blue  12 CS  $1,234.50  14,814.00"
SECOND = "2  00124  Bolt  3 EA  0.25  0.75"


def line(raw_text: str = FIRST, **overrides: Any) -> dict[str, Any]:
    values = {
        "qty": "12",
        "unit_price": "1234.50",
        "extended_price": "14814.00",
        "raw_text": raw_text,
    }
    values.update(overrides)
    return a_line(**values)


def check(*lines: dict[str, Any], source: str = SOURCE) -> list[tuple[str, str]]:
    extraction = PurchaseOrderExtraction.model_validate(a_document(lines=list(lines)))
    found = check_line_grounding(extraction, source)
    assert all(isinstance(w, ExtractionWarning) and w.details is None for w in found)
    return [(w.code, w.path) for w in found]


def test_values_printed_in_their_line_are_not_flagged() -> None:
    second = line(SECOND, qty="3", unit_price="0.25", extended_price="0.75")
    assert check(line(), second) == []


def test_a_value_printed_on_another_line_is_flagged_on_its_field() -> None:
    # The model put line 2's qty on line 1: printed, but not in this line.
    assert check(line(qty="3")) == [("line_ungrounded", "lines.0.qty")]
    assert check(line(SECOND, qty="3", unit_price="1234.50", extended_price="0.75")) == [
        ("line_ungrounded", "lines.0.unit_price")
    ]


def test_a_value_printed_nowhere_is_left_to_grounding() -> None:
    # check_grounding already says `ungrounded`: no double flag (Q-W4).
    assert check(line(qty="99", unit_price="7.77", extended_price="5555")) == []


@pytest.mark.parametrize(
    ("printed", "field", "value"),
    [
        ("$1,234.50", "unit_price", "1234.5"),
        ("(5.00)", "extended_price", "-5"),
        ("12.50/C", "unit_price", "12.50"),
        ("-14.35", "unit_price", "-14.35"),
    ],
)
def test_printed_forms_match_by_value(printed: str, field: str, value: str) -> None:
    raw = f"7  X-1  Thing  1 EA  {printed}"
    values: dict[str, Any] = {"qty": "1", "unit_price": None, "extended_price": None}
    values[field] = value
    assert check(line(raw, **values), source=f"PO 1\n{raw}\n") == []


def test_null_fields_are_skipped() -> None:
    assert check(line(qty=None, unit_price=None, extended_price=None)) == []


def test_a_raw_text_not_in_the_document_is_flagged() -> None:
    invented = "1  00123-A  Widget, red  12 CS  $1,234.50  14,814.00"
    assert check(line(invented)) == [("raw_text_not_found", "lines.0.raw_text")]


def test_raw_text_is_matched_ignoring_whitespace_and_case() -> None:
    assert check(line("1 00123-a widget,BLUE 12 cs $1,234.50 14,814.00")) == []


def test_a_wrapped_row_is_found_by_its_segments() -> None:
    # A PDF row whose description wraps: the continuation is on a later text line.
    source = (
        "1  00123-A  Widget, blue  12 CS  $1,234.50  14,814.00\n"
        "2  00124  Bolt  3 EA  0.25  0.75\n"
        "with a long tail\n"
    )
    joined = "1  00123-A  Widget, blue  12 CS  $1,234.50  14,814.00\nwith a long tail"
    assert check(line(joined), source=source) == []
    missing = "1  00123-A  Widget, blue  12 CS  $1,234.50  14,814.00\nnot printed"
    assert check(line(missing), source=source) == [("raw_text_not_found", "lines.0.raw_text")]


def test_fullwidth_digits_are_read_after_nfkc() -> None:
    raw = f"1  00123-A  Widget  {chr(0xFF11)}{chr(0xFF12)} CS  $1,234.50  14,814.00"
    assert check(line(raw), source=f"{raw}\n") == []


def test_a_comment_line_checks_only_its_raw_text() -> None:
    comment = a_line(
        raw_text="Deliver to dock 4",
        line_type="comment",
        qty=None,
        unit_price=None,
        customer_part_number=None,
        description="Deliver to dock 4",
        uom=None,
        line_no=None,
    )
    assert check(comment, source="Deliver to dock 4\n") == []
    assert check(comment, source="Deliver to dock 5\n") == [
        ("raw_text_not_found", "lines.0.raw_text")
    ]


def test_a_value_over_40_digits_never_matches_and_never_flags_twice() -> None:
    huge = "1" * 41
    raw = f"1  X  Thing  {huge} EA"
    assert check(line(raw, qty=huge, unit_price=None, extended_price=None), source=raw) == []


def test_raw_text_and_value_warnings_come_in_line_order() -> None:
    invented = "1  00123-A  Widget, red  3 CS  $1,234.50  14,814.00"
    second = line(SECOND, qty="12", unit_price="0.25", extended_price="0.75")
    assert check(line(invented), second) == [
        ("raw_text_not_found", "lines.0.raw_text"),
        ("line_ungrounded", "lines.0.qty"),
        ("line_ungrounded", "lines.1.qty"),
    ]


def test_linear_time_on_a_large_source_and_many_lines() -> None:
    source = ("0 " * 2_000 + "\n") * 60 + SOURCE  # about 250 KB
    lines = [line() for _ in range(200)]
    start = time.perf_counter()
    assert check(*lines, source=source) == []
    assert time.perf_counter() - start < 2


def test_a_negative_value_printed_on_another_line_is_flagged() -> None:
    source = "PO 1\n1  Widget  2 EA  3.50  7.00\n2  Credit  1 EA  5.00  5.00\n"
    credit = a_line(
        qty="1",
        unit_price="-5.00",
        extended_price="-7.00",  # line 1's amount, by magnitude, on the credit line
        raw_text="2  Credit  1 EA  5.00  5.00",
        line_type="charge",
    )
    extraction = PurchaseOrderExtraction.model_validate(a_document(lines=[credit]))
    found = [(w.code, w.path) for w in check_line_grounding(extraction, source)]
    assert found == [("line_ungrounded", "lines.0.extended_price")]
