"""The warnings the flag-only checks give on a case (docs/plans/m1-extraction-checks.md D7).

Appended by `files.build_files` to the case's own `expected_extraction_warnings`, in the
pipeline's order (`app.extraction.checks.run_checks`), after grounding:
- line grounding: nothing. A truth's raw_text is printed and holds its numbers
  (`tests/evals/test_fixtures.py`), and a sheet's lines are its cells (the oracle test);
- consistency (`check_consistency`): on the truth; for a sheet, on what PR 5 builds with
  the oracle mapping (gap rows included, as the pipeline builds them);
- `suspected_injection` at `document`: declared by the case (`Case.suspected_injection`),
  never computed by running the detector, so the fixture test compares two independent
  things (D9);
- `not_verified_against_source` at `document` for an image-only case (a scan).

The input is the truth (or the oracle), never a recording: the metas say what the checks
give on a correct extraction, so a replay compares what they gave on the model's.
"""

from app.extraction.checks import DOCUMENT_PATH, check_consistency
from app.extraction.inputs import ParsedDocument, run_parsers
from app.extraction.schema import PurchaseOrderExtraction
from app.extraction.spreadsheet import build_extraction
from evals.generate import oracle
from evals.generate.render import Rendered
from evals.generate.spec import Case, ScanDoc, SheetDoc, WarningSpec


def _oracle_extraction(document: SheetDoc, rendered: Rendered) -> PurchaseOrderExtraction:
    parsed = run_parsers(rendered.source)
    if not isinstance(parsed, ParsedDocument) or parsed.table is None:
        raise ValueError("a sheet case must parse to a table")
    extraction, _ = build_extraction(oracle.column_mapping(document.oracle), parsed.table)
    return extraction


def check_warnings(
    case: Case, rendered: Rendered, truth: PurchaseOrderExtraction
) -> tuple[WarningSpec, ...]:
    document = case.document
    checked = _oracle_extraction(document, rendered) if isinstance(document, SheetDoc) else truth
    found = [WarningSpec(w.code, w.path) for w in check_consistency(checked)]
    if case.suspected_injection:
        found.append(WarningSpec("suspected_injection", DOCUMENT_PATH))
    if isinstance(document, ScanDoc):
        found.append(WarningSpec("not_verified_against_source", DOCUMENT_PATH))
    return tuple(found)
