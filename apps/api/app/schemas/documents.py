"""Documents as the API shows them (M1 PR 13, plan D7).

Never `sha256`, `storage_path`, `uploaded_by` or `sender_email`: the hash is a content
fingerprint, the path an internal key, and the other two are personal data.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

DocumentStatus = Literal["awaiting_upload", "received", "extracting", "extracted", "failed"]
DocumentSource = Literal["upload", "email"]


class Document(BaseModel):
    id: UUID
    status: DocumentStatus
    error_code: str | None
    mime: str
    size_bytes: int
    original_filename: str
    page_count: int | None
    source: DocumentSource
    received_at: datetime
    created_at: datetime
    updated_at: datetime


class DocumentUploadResponse(Document):
    """`duplicate`: the same file was already in this organization; nothing new was made."""

    duplicate: bool


class DocumentList(BaseModel):
    documents: list[Document]


# The columns behind `Document`, in its field order (schema-qualified reads only).
DOCUMENT_COLUMNS = (
    "d.id, d.status, d.error_code, d.mime, d.size_bytes, d.original_filename,"
    " d.page_count, d.source, d.received_at, d.created_at, d.updated_at"
)
