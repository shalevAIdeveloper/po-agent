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

import re
import unicodedata
from datetime import date
from decimal import Decimal
from typing import Final, Literal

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
