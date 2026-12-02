"""Flag-only checks after the model call (docs/plans/m1-extraction-checks.md, D1-D5, D9).

Run by `extract_po` and `extract_spreadsheet` on an extracted result, in a fixed order:
1. grounding (Q16, `grounding.check_grounding`): text inputs only;
2. not verified: an extraction whose grounding didn't run (image-only input, or the check
   crashed) gets one `not_verified_against_source` at `document`, so "no warnings" can
   never be read as "verified" from the warnings alone (`sec` L2 of PR 3).

No check changes a value; none adds details; none logs a value or document text. Each
runs inside its own `try`: a crash costs a `check_failed` warning (or, for grounding,
the `not_verified` marker), never the paid call (`sec` M1).
"""

import re
from dataclasses import dataclass
from typing import Final

import structlog

from app.extraction.grounding import ExtractionWarning, check_grounding
from app.extraction.schema import PurchaseOrderExtraction

log = structlog.get_logger("app.extraction")

DOCUMENT_PATH: Final = "document"


@dataclass(frozen=True, slots=True)
class InjectionMarkers:
    """The delimiter and role-heading patterns of the prompt that reads this input
    (`extract` for `extract_po`, `column_mapping` for sheets): passed in, so this module
    doesn't import the extractors that call it."""

    delimiters: re.Pattern[str]
    role_heading: re.Pattern[str]


def run_checks(
    extraction: PurchaseOrderExtraction,
    source_text: str | None,
    markers: InjectionMarkers,
) -> tuple[tuple[ExtractionWarning, ...], bool]:
    """The warnings of every check, in order, and whether grounding ran.

    `source_text`: the text the model read (PDF text layer, EML body, the sheet's
    cells), in its original form; None (or blank) for image-only input."""
    warnings: list[ExtractionWarning] = []
    grounding_checked = False
    if source_text is not None and source_text.strip():
        try:
            warnings += check_grounding(extraction, source_text)
            grounding_checked = True
        except Exception as error:
            # The reviewer sees "not verified"; the log has the error type only.
            log.warning("extraction.grounding_failed", error_type=type(error).__name__)
    if not grounding_checked:
        warnings.append(ExtractionWarning(code="not_verified_against_source", path=DOCUMENT_PATH))
    return tuple(warnings), grounding_checked
