"""An extraction as the API shows it (M1 PR 14, Q-PR14-7; OD23; D2a).

Never `raw_output`, cost, tokens, `validation_errors`, `prompt_sha256` or `parse_path`:
the model's raw text and the costs are for admins through `llm_calls`; the parse record is
the worker's (no API access to `parses`). `parsed` is validated as `po_extraction.v1` on
read: a stored value that doesn't validate is a 500, never shown half-typed.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from app.extraction.schema import PurchaseOrderExtraction

ExtractionStatus = Literal["running", "succeeded", "failed"]


class WarningDetailsView(BaseModel):
    """Spreadsheet facts behind a warning (M1-SHEET-STORE): sheet names, skipped row
    numbers and their texts, hidden row and column counts, a count. Document content."""

    names: list[str] = Field(default_factory=list)
    rows: list[int] = Field(default_factory=list)
    texts: list[str] = Field(default_factory=list)
    hidden_rows: int | None = None
    hidden_columns: int | None = None
    count: int | None = None


class ExtractionWarningView(BaseModel):
    code: str
    path: str | None
    details: WarningDetailsView | None


class ValueSourceView(BaseModel):
    """The sheet cell a header value came from: row number and column letter."""

    path: str
    row: int
    column: str


class DocumentExtraction(BaseModel):
    id: UUID
    status: ExtractionStatus
    error_code: str | None
    error_message: str | None
    schema_version: str | None
    prompt_version: str | None
    model: str | None
    parsed: PurchaseOrderExtraction | None
    warnings: list[ExtractionWarningView]
    sources: list[ValueSourceView]
    # False: not checked (image-only input or the check failed), never "all grounded".
    grounding_checked: bool | None
    created_at: datetime
    finished_at: datetime | None
