"""A parsed document in, an `ExtractionResult` out: the one dispatch (owner decision Q-PR7-7).

The extraction worker (PR 14) and the eval runner (`evals/run.py`) both call
`extract_parsed`, so the evals measure exactly the code and prompt inputs production uses:
- a spreadsheet (`ParsedDocument.table`) goes to `extract_spreadsheet` with the mapping
  settings and the parser's warnings (a sheet warning without a usable name still shows);
- everything else goes to `extract_po` with `to_document_input()`: the EML `From` /
  `Date` claims are its only metadata, PDFs and images have none. Adding upload metadata
  here later changes the prompt input, so every eval recording must be made again.

An `ExtractionCallError` (a transport error, or a replay miss) is raised as is.
"""

from dataclasses import dataclass

from app.extraction.extract import ExtractionResult, ExtractionSettings, extract_po
from app.extraction.inputs import ParsedDocument
from app.extraction.spreadsheet import extract_spreadsheet
from app.llm.client import LLMClient


@dataclass(frozen=True, slots=True)
class PipelineSettings:
    extraction: ExtractionSettings  # extract_po (PDF, image, email)
    mapping: ExtractionSettings  # map_columns (XLSX, CSV)


async def extract_parsed(
    client: LLMClient, parsed: ParsedDocument, settings: PipelineSettings
) -> ExtractionResult:
    if parsed.table is not None:
        return await extract_spreadsheet(
            client, parsed.table, settings.mapping, input_warnings=parsed.warnings
        )
    return await extract_po(client, parsed.to_document_input(), settings.extraction)
