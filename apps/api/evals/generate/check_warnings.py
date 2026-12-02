"""The warnings the flag-only checks give on a case (docs/plans/m1-extraction-checks.md D7).

Appended by `files.build_files` to the case's own `expected_extraction_warnings`, in the
pipeline's order (`app.extraction.checks.run_checks`): after grounding,
- `not_verified_against_source` at `document` for an image-only case (a scan): grounding
  can't run without a text layer.

The truth is the input, never a recording: the metas say what the checks give on a
correct extraction, so a replay compares what they gave on the model's.
"""

from app.extraction.checks import DOCUMENT_PATH
from evals.generate.spec import Case, ScanDoc, WarningSpec


def check_warnings(case: Case) -> tuple[WarningSpec, ...]:
    found: list[WarningSpec] = []
    if isinstance(case.document, ScanDoc):
        found.append(WarningSpec("not_verified_against_source", DOCUMENT_PATH))
    return tuple(found)
