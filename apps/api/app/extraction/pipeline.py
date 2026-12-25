"""A parsed document in, an `ExtractionResult` out: the one dispatch (owner decision Q-PR7-7).

The extraction worker (PR 14) and the eval runner (`evals/run.py`) both call
`extract_parsed`, so the evals measure exactly the code and prompt inputs production uses:
- a spreadsheet (`ParsedDocument.table`) goes to `extract_spreadsheet` with the mapping
  settings and the parser's warnings (a sheet warning without a usable name still shows);
- everything else goes to `extract_po` with `to_document_input()`: the EML `From` /
  `Date` claims are its only metadata, PDFs and images have none. Adding upload metadata
  here later changes the prompt input, so every eval recording must be made again.

An `ExtractionCallError` (a transport error, or a replay miss) is raised as is.

An email has no pages (D8 of docs/plans/m1-extraction-checks.md): every line of an `eml`
extraction gets `page` null after the call (`without_pages`). The EML `page_count` of 1
is a parser convention, not a printed page number, so a model's `1` is inferred, never
read (product principle 2). Only that field, only for `eml`: the model input is
unchanged, and the model's own answer stays in `calls` (the audit trail). No warning and
no log: null is the correct value here, not an uncertainty (Q-W12). If the step itself
fails, the result is returned as the model gave it and only the error type is logged.

`pipeline_settings` turns the app settings into the two call settings, for the worker
(PR 14) and `evals --live` alike (M1 PR 8, D2). It leaves `document_salt` unset: each
extraction then keys its delimiter id with a fresh random salt (`extract.document_id`).
Only the evals set it, to their fixed non-secret constant, so recordings replay.
"""

import dataclasses
from dataclasses import dataclass, field

import structlog

from app.config import Settings
from app.extraction.column_mapping import mapping_settings
from app.extraction.extract import ExtractionResult, ExtractionSettings, extract_po
from app.extraction.inputs import ParsedDocument
from app.extraction.schema import PurchaseOrderExtraction
from app.extraction.spreadsheet import extract_spreadsheet
from app.llm.client import LLMClient
from app.llm.errors import LLMError

log = structlog.get_logger("app.extraction")


@dataclass(frozen=True, slots=True)
class PipelineSettings:
    extraction: ExtractionSettings  # extract_po (PDF, image, email)
    mapping: ExtractionSettings  # map_columns (XLSX, CSV)
    # The key of `document_id`. None (production): a fresh random salt per extraction.
    # Never in a repr; a fixed value only for the evals (`evals.recordings`).
    document_salt: bytes | None = field(default=None, repr=False)


def pipeline_settings(settings: Settings) -> PipelineSettings:
    """extract_po: `LLM_EXTRACTION_MODEL`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_EFFORT`;
    map_columns: `LLM_MAPPING_MODEL` with the mapping's own limits (`mapping_settings`).
    A missing model is `llm_config` with the setting names only."""
    extraction, mapping = settings.llm_extraction_model, settings.llm_mapping_model
    if not extraction or not mapping:
        missing = [
            name
            for name, value in (
                ("LLM_EXTRACTION_MODEL", extraction),
                ("LLM_MAPPING_MODEL", mapping),
            )
            if not value
        ]
        raise LLMError("llm_config", detail=f"missing: {', '.join(missing)}")
    return PipelineSettings(
        extraction=ExtractionSettings(
            model=extraction,
            max_output_tokens=settings.llm_max_output_tokens,
            effort=settings.llm_effort,
        ),
        mapping=mapping_settings(mapping),
    )


async def extract_parsed(
    client: LLMClient, parsed: ParsedDocument, settings: PipelineSettings
) -> ExtractionResult:
    if parsed.table is not None:
        return await extract_spreadsheet(
            client, parsed.table, settings.mapping, input_warnings=parsed.warnings
        )
    result = await extract_po(
        client, parsed.to_document_input(), settings.extraction, salt=settings.document_salt
    )
    if parsed.kind == "eml" and result.status == "extracted" and result.extraction is not None:
        try:
            return dataclasses.replace(result, extraction=without_pages(result.extraction))
        except Exception as error:
            # After the paid call (`sec` L3): the result as the model gave it, never lost.
            # The log has the error type only.
            log.warning("extraction.page_step_failed", error_type=type(error).__name__)
    return result


def without_pages(extraction: PurchaseOrderExtraction) -> PurchaseOrderExtraction:
    """`extraction` with every line's `page` null; nothing else changes. A copy, not a
    second validation (null is always a valid `page`)."""
    lines = [line.model_copy(update={"page": None}) for line in extraction.lines]
    return extraction.model_copy(update={"lines": lines})
