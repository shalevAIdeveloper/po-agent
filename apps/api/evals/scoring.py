"""Scoring one extraction against its `expected.json` (M1 PR 7, ADR 0015).

Rules (docs/plans/m1-pr7.md "Scoring rules", owner decisions Q-PR7-4 and Q8):
- **Normalization**: every string is trimmed and its whitespace runs (line breaks
  included) collapse to one space. Names, `payment_terms`, `notes`, address parts and the
  `*_date_raw` fields compare case-insensitively; `description` and an address `raw_text`
  are also punctuation-folded (every Unicode punctuation character counts as a space).
  Part numbers and the PO number are exact after that (case and dashes matter, prompt
  rule 3). `uom` is upper-cased, as written (no synonyms). `currency`, `line_type` and
  `document_type` are exact. Dates compare as ISO dates. `qty`, `price_per`, `line_no`
  and `page` are exact by value (`12` equals `12.0`); `unit_price` within 0.005 and
  `extended_price` / `order_total` within 0.01, both inclusive. `null` equals only `null`.
- **Outcomes**: `correct`, `wrong`, `missed` (a value expected, null predicted),
  `invented` (null expected, a value predicted), `correct_null` (both null).

The schema refuses `""` and blank strings, so "absent" is always `null` here.
"""

from __future__ import annotations

import dataclasses
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING, Final, Literal

from pydantic import BaseModel

from app.extraction.schema import PurchaseOrderExtraction

if TYPE_CHECKING:
    from evals.align import Alignment

SCORING_VERSION: Final = "eval_scoring.v1"

Outcome = Literal["correct", "wrong", "missed", "invented", "correct_null"]
OUTCOMES: Final[tuple[Outcome, ...]] = ("correct", "wrong", "missed", "invented", "correct_null")

# How a field's two values are compared.
Kind = Literal["text", "folded", "exact", "uom", "code", "date", "number", "price", "total"]

PRICE_TOLERANCE: Final = Decimal("0.005")
TOTAL_TOLERANCE: Final = Decimal("0.01")

# Header fields scored as one value each; the two addresses are scored part by part.
HEADER_KINDS: Final[dict[str, Kind]] = {
    "customer_name": "text",
    "customer_po_number": "exact",
    "po_date_raw": "text",
    "po_date": "date",
    "requested_ship_date_raw": "text",
    "requested_ship_date": "date",
    "order_total": "total",
    "currency": "code",
    "payment_terms": "text",
    "notes": "text",
}
ADDRESS_FIELDS: Final = ("ship_to", "bill_to")
ADDRESS_KINDS: Final[dict[str, Kind]] = {
    "raw_text": "folded",
    "name": "text",
    "attention": "text",
    "line1": "text",
    "line2": "text",
    "city": "text",
    "state": "text",
    "postal_code": "text",
    "country": "text",
}
# Never scored: `raw_text` (only "present and grounded"), `confidence`.
LINE_KINDS: Final[dict[str, Kind]] = {
    "line_no": "number",
    "line_type": "code",
    "customer_part_number": "exact",
    "vendor_part_number": "exact",
    "description": "folded",
    "qty": "number",
    "uom": "uom",
    "unit_price": "price",
    "price_per": "number",
    "extended_price": "total",
    "page": "number",
}

_WHITESPACE_RE: Final = re.compile(r"\s+")

Value = str | int | Decimal | date | None


def collapse(text: str) -> str:
    """Trimmed, every whitespace run (line breaks included) one space."""
    return _WHITESPACE_RE.sub(" ", text).strip()


def fold_punctuation(text: str) -> str:
    """Every Unicode punctuation character (category P*) as a space."""
    return "".join(" " if unicodedata.category(ch).startswith("P") else ch for ch in text)


def normalize_text(text: str, kind: Kind) -> str:
    if kind == "text":
        return collapse(text).casefold()
    if kind == "folded":
        return collapse(fold_punctuation(text)).casefold()
    if kind == "uom":
        return collapse(text).upper()
    if kind == "exact":
        return collapse(text)
    if kind == "code":
        return text
    raise ValueError(f"not a text kind: {kind}")


def _equal(kind: Kind, expected: Value, predicted: Value) -> bool:
    if kind in ("text", "folded", "exact", "uom", "code"):
        if not isinstance(expected, str) or not isinstance(predicted, str):
            return False
        return normalize_text(expected, kind) == normalize_text(predicted, kind)
    if kind == "date":
        return isinstance(expected, date) and isinstance(predicted, date) and expected == predicted
    if not isinstance(expected, int | Decimal) or not isinstance(predicted, int | Decimal):
        return False
    if isinstance(expected, bool) or isinstance(predicted, bool):
        return False
    difference = abs(Decimal(expected) - Decimal(predicted))
    if kind == "number":
        return difference == 0
    if kind == "price":
        return difference <= PRICE_TOLERANCE
    if kind == "total":
        return difference <= TOTAL_TOLERANCE
    raise ValueError(f"unknown kind: {kind}")


def compare(kind: Kind, expected: Value, predicted: Value) -> Outcome:
    """The outcome of one field."""
    if expected is None:
        return "correct_null" if predicted is None else "invented"
    if predicted is None:
        return "missed"
    return "correct" if _equal(kind, expected, predicted) else "wrong"


# --- one case ------------------------------------------------------------------------------

Section = Literal["document_type", "header", "lines"]


@dataclass(frozen=True, slots=True)
class FieldResult:
    """One scored field. `path` names the instance (`lines.3.qty`: expected line 3);
    `field` the metric key it counts for (`lines.qty`). Values are document data: they
    never appear in a repr, the console or a log line."""

    path: str
    field: str
    section: Section
    outcome: Outcome
    expected: Value = dataclasses.field(default=None, repr=False)
    predicted: Value = dataclasses.field(default=None, repr=False)


class NotScored:
    """`meta.not_scored`: `header.<field>`, `header.<address>[.<part>]`,
    `lines.<i>.<field>` (expected line i) and `lines.*.<field>`."""

    def __init__(self, paths: Iterable[str] = ()) -> None:
        self._exact: set[str] = set()
        self._prefixes: set[str] = set()
        self._any_line: set[str] = set()
        for path in paths:
            parts = path.split(".")
            if parts[0] == "lines" and len(parts) == 3 and parts[1] == "*":
                self._any_line.add(parts[2])
            else:
                self._exact.add(path)
                self._prefixes.add(path + ".")

    def skips(self, path: str) -> bool:
        if path in self._exact or any(path.startswith(p) for p in self._prefixes):
            return True
        parts = path.split(".")
        return parts[0] == "lines" and len(parts) == 3 and parts[2] in self._any_line


def _field_value(model: BaseModel | None, name: str) -> Value:
    if model is None:
        return None
    value: Value = getattr(model, name)
    return value


def score_fields(
    expected: PurchaseOrderExtraction,
    predicted: PurchaseOrderExtraction | None,
    alignment: Alignment,
    not_scored: NotScored | None = None,
) -> list[FieldResult]:
    """Every scored field of the case. `predicted` None is a failed extraction: every
    expected value is missed, every expected line is missed, `document_type` is wrong."""
    skip = not_scored or NotScored()
    results: list[FieldResult] = []

    def add(path: str, field: str, section: Section, kind: Kind, exp: Value, pred: Value) -> None:
        if not skip.skips(path):
            outcome = compare(kind, exp, pred)
            results.append(FieldResult(path, field, section, outcome, exp, pred))

    doc_pred = None if predicted is None else predicted.document_type
    doc_outcome: Outcome = "correct" if doc_pred == expected.document_type else "wrong"
    results.append(
        FieldResult(
            "document_type",
            "document_type",
            "document_type",
            doc_outcome,
            expected.document_type,
            doc_pred,
        )
    )

    exp_header = expected.header
    pred_header = None if predicted is None else predicted.header
    for name, kind in HEADER_KINDS.items():
        path = f"header.{name}"
        add(
            path,
            path,
            "header",
            kind,
            _field_value(exp_header, name),
            _field_value(pred_header, name),
        )
    for address in ADDRESS_FIELDS:
        exp_address = getattr(exp_header, address)
        pred_address = None if pred_header is None else getattr(pred_header, address)
        for part, kind in ADDRESS_KINDS.items():
            path = f"header.{address}.{part}"
            add(
                path,
                path,
                "header",
                kind,
                _field_value(exp_address, part),
                _field_value(pred_address, part),
            )

    partner = dict(alignment.pairs)
    for i, line in enumerate(expected.lines):
        j = partner.get(i)
        pred_line = None if predicted is None or j is None else predicted.lines[j]
        for name, kind in LINE_KINDS.items():
            add(
                f"lines.{i}.{name}",
                f"lines.{name}",
                "lines",
                kind,
                _field_value(line, name),
                _field_value(pred_line, name),
            )
    return results


# --- counts and rates ----------------------------------------------------------------------


def ratio(numerator: int, denominator: int) -> Fraction | None:
    """None when there is nothing to divide by (the metric doesn't apply)."""
    return None if denominator == 0 else Fraction(numerator, denominator)


@dataclass(slots=True)
class Counts:
    """Integer counts; every rate is derived from them (ADR 0015)."""

    cases: int = 0
    header_correct: int = 0
    header_scored: int = 0  # header fields and address parts with a non-null truth
    line_correct: int = 0
    line_scored: int = 0  # fields of every expected line with a non-null truth
    document_type_correct: int = 0
    document_type_scored: int = 0
    invented: int = 0
    null_truth: int = 0  # scored fields whose truth is null (document_type excluded)
    correct_null: int = 0
    lines_expected: int = 0
    lines_matched: int = 0
    lines_extra: int = 0  # unmatched predicted lines that are not a known gap
    lines_known_gap: int = 0

    def add(self, other: Counts) -> None:
        for name in (f.name for f in dataclasses.fields(self)):
            setattr(self, name, getattr(self, name) + getattr(other, name))

    @property
    def header_accuracy(self) -> Fraction | None:
        return ratio(self.header_correct, self.header_scored)

    @property
    def line_field_accuracy(self) -> Fraction | None:
        return ratio(self.line_correct, self.line_scored)

    @property
    def document_type_accuracy(self) -> Fraction | None:
        return ratio(self.document_type_correct, self.document_type_scored)

    @property
    def invented_rate(self) -> Fraction | None:
        return ratio(self.invented, self.null_truth)

    @property
    def correct_null_rate(self) -> Fraction | None:
        return ratio(self.correct_null, self.null_truth)

    def line_precision(self, *, with_known_gap: bool = False) -> Fraction | None:
        predicted = self.lines_matched + self.lines_extra
        if with_known_gap:
            predicted += self.lines_known_gap
        return ratio(self.lines_matched, predicted)

    @property
    def line_recall(self) -> Fraction | None:
        return ratio(self.lines_matched, self.lines_expected)

    def line_f1(self, *, with_known_gap: bool = False) -> Fraction | None:
        """2 matched / (expected + predicted). The gated F1 leaves known-gap lines out."""
        predicted = self.lines_matched + self.lines_extra
        if with_known_gap:
            predicted += self.lines_known_gap
        return ratio(2 * self.lines_matched, self.lines_expected + predicted)


def count(results: Iterable[FieldResult], alignment: Alignment, expected_lines: int) -> Counts:
    counts = Counts(cases=1)
    for result in results:
        if result.section == "document_type":
            counts.document_type_scored += 1
            counts.document_type_correct += result.outcome == "correct"
            continue
        truth = result.outcome in ("correct", "wrong", "missed")
        if result.section == "header":
            counts.header_scored += truth
            counts.header_correct += result.outcome == "correct"
        else:
            counts.line_scored += truth
            counts.line_correct += result.outcome == "correct"
        counts.null_truth += not truth
        counts.invented += result.outcome == "invented"
        counts.correct_null += result.outcome == "correct_null"
    counts.lines_expected = expected_lines
    counts.lines_matched = len(alignment.pairs)
    counts.lines_extra = len(alignment.extra)
    counts.lines_known_gap = len(alignment.known_gap)
    return counts
