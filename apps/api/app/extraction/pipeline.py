"""A parsed document in, an `ExtractionResult` out: the one dispatch (owner decision Q-PR7-7).

The extraction worker (PR 14) and the eval runner (`evals/run.py`) both call
`extract_parsed`, so the evals measure exactly the code and prompt inputs production uses:
- a spreadsheet (`ParsedDocument.table`) goes to `extract_spreadsheet` with the mapping
  settings and the parser's warnings (a sheet warning without a usable name still shows);
- everything else goes to `extract_po` with `to_document_input()`: the EML `From` /
  `Date` claims are its only metadata, PDFs and images have none. Adding upload metadata
  here later changes the prompt input, so every eval recording must be made again.

An `ExtractionCallError` (a transport error, or a replay miss) is raised as is.

`pipeline_settings` turns the app settings into the two call settings, for the worker
(PR 14) and `evals --live` alike (M1 PR 8, D2). It leaves `document_salt` unset: each
extraction then keys its delimiter id with a fresh random salt (`extract.document_id`).
Only the evals set it, to their fixed non-secret constant, so recordings replay.
"""

from dataclasses import dataclass, field

from app.config import Settings
from app.extraction.column_mapping import mapping_settings
from app.extraction.extract import ExtractionResult, ExtractionSettings, extract_po
from app.extraction.inputs import ParsedDocument
from app.extraction.spreadsheet import extract_spreadsheet
from app.llm.client import LLMClient
from app.llm.errors import LLMError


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
    return await extract_po(
        client, parsed.to_document_input(), settings.extraction, salt=settings.document_salt
    )
