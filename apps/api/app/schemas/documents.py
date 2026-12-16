"""Documents as the API shows them (M1 PR 13, plan D7).

Never `sha256`, `storage_path`, `uploaded_by` or `sender_email`: the hash is a content
fingerprint, the path an internal key, and the other two are personal data.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, model_validator

from app.messages import document_error_message

DocumentStatus = Literal["awaiting_upload", "received", "extracting", "extracted", "failed"]
DocumentSource = Literal["upload", "email"]


class Document(BaseModel):
    id: UUID
    status: DocumentStatus
    error_code: str | None
    # The fixed sentence for `error_code` (Q-PR14-8): server-owned text, never advice.
    error_message: str | None = None
    mime: str
    size_bytes: int
    original_filename: str
    page_count: int | None
    source: DocumentSource
    received_at: datetime
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _message(self) -> "Document":
        self.error_message = document_error_message(self.error_code)
        return self


class DocumentUploadResponse(Document):
    """`duplicate`: the same file was already in this organization; nothing new was made."""

    duplicate: bool


class DocumentList(BaseModel):
    documents: list[Document]
