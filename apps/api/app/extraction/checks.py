"""Flag-only checks after the model call (docs/plans/m1-extraction-checks.md, D1-D5, D9).

Run by `extract_po` and `extract_spreadsheet` on an extracted result, in a fixed order:
1. grounding (Q16, `grounding.check_grounding`): text inputs only;
2. line grounding (`check_line_grounding`): text inputs only;
3. not verified: an extraction whose grounding didn't run (image-only input, or the check
   crashed) gets one `not_verified_against_source` at `document`, so "no warnings" can
   never be read as "verified" from the warnings alone (`sec` L2 of PR 3);
4. `check_failed` at `checks.<name>` for each of the checks after grounding that crashed.

No check changes a value; none adds details; none logs a value or document text. Each
runs inside its own `try`: a crash costs a warning, never the paid call (`sec` M1).

Passing every check means "consistent with the printed text", never "correct".
"""

import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

import structlog

from app.extraction.grounding import (
    ExtractionWarning,
    check_grounding,
    fold,
    numbers,
    too_long,
)
from app.extraction.schema import PurchaseOrderExtraction

log = structlog.get_logger("app.extraction")

DOCUMENT_PATH: Final = "document"
_LINE_NUMBERS: Final = ("qty", "unit_price", "extended_price")


@dataclass(frozen=True, slots=True)
class InjectionMarkers:
    """The delimiter and role-heading patterns of the prompt that reads this input
    (`extract` for `extract_po`, `column_mapping` for sheets): passed in, so this module
    doesn't import the extractors that call it."""

    delimiters: re.Pattern[str]
    role_heading: re.Pattern[str]


# --- (1) line grounding ---------------------------------------------------------------


def _raw_text_found(raw_text: str, folded_source: str) -> bool:
    """Whitespace-insensitive substring (as `evals.scoring.grounded_lines`); a row wrapped
    over text lines is found when each of its non-blank lines is (Q-W3)."""
    if fold(raw_text) in folded_source:
        return True
    segments = [fold(segment) for segment in raw_text.split("\n")]
    segments = [segment for segment in segments if segment]
    return len(segments) > 1 and all(segment in folded_source for segment in segments)


def check_line_grounding(
    extraction: PurchaseOrderExtraction, source_text: str
) -> tuple[ExtractionWarning, ...]:
    """Each line's raw_text is in the source; its qty / unit_price / extended_price are
    printed in its own raw_text (by value, as grounding reads numbers; `price_per` is not
    checked, Q16).

    - `raw_text_not_found` at `lines.<i>.raw_text`: the raw_text isn't in the source.
    - `line_ungrounded` at `lines.<i>.<field>`: the value is printed in the document, but
      not in this line's raw_text (it may belong to another line). A value printed
      nowhere is grounding's `ungrounded` only, never flagged twice (Q-W4).

    Weak by nature: a small number grounds easily (qty 1 matches the printed line number
    "1"), so "grounded in its line" means "printed in it", never "correct".
    """
    folded_source = fold(source_text)
    printed = numbers(source_text)
    warnings: list[ExtractionWarning] = []
    for index, line in enumerate(extraction.lines):
        if not _raw_text_found(line.raw_text, folded_source):
            warnings.append(
                ExtractionWarning(code="raw_text_not_found", path=f"lines.{index}.raw_text")
            )
        in_line: set[Decimal] | None = None
        for field in _LINE_NUMBERS:
            value: Decimal | None = getattr(line, field)
            if value is None or too_long(value):
                continue
            magnitude = value.copy_abs()
            if magnitude not in printed:
                continue  # grounding's `ungrounded`
            if in_line is None:
                in_line = numbers(line.raw_text)
            if magnitude not in in_line:
                warnings.append(
                    ExtractionWarning(code="line_ungrounded", path=f"lines.{index}.{field}")
                )
    return tuple(warnings)


# --- all of them ------------------------------------------------------------------------


def run_checks(
    extraction: PurchaseOrderExtraction,
    source_text: str | None,
    markers: InjectionMarkers,
) -> tuple[tuple[ExtractionWarning, ...], bool]:
    """The warnings of every check, in order, and whether grounding ran.

    `source_text`: the text the model read (PDF text layer, EML body, the sheet's
    visible cells), in its original form; None (or blank) for image-only input."""
    text = source_text if source_text is not None and source_text.strip() else None
    warnings: list[ExtractionWarning] = []
    failed: list[ExtractionWarning] = []

    def guarded(name: str, check: Callable[[], tuple[ExtractionWarning, ...]]) -> None:
        try:
            warnings.extend(check())
        except Exception as error:
            # The log has the check and the error type only, never the message.
            log.warning("extraction.check_failed", check=name, error_type=type(error).__name__)
            failed.append(ExtractionWarning(code="check_failed", path=f"checks.{name}"))

    grounding_checked = False
    if text is not None:
        try:
            warnings.extend(check_grounding(extraction, text))
            grounding_checked = True
        except Exception as error:
            # The reviewer sees "not verified"; the log has the error type only.
            log.warning("extraction.grounding_failed", error_type=type(error).__name__)
        guarded("line_grounding", lambda: check_line_grounding(extraction, text))
    if not grounding_checked:
        warnings.append(ExtractionWarning(code="not_verified_against_source", path=DOCUMENT_PATH))
    return (*warnings, *failed), grounding_checked
