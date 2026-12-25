"""Documents: upload, read and list (M1 PR 13, plan D2/D7). No business logic here."""

from typing import Annotated, Any
from uuid import UUID

import structlog
from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.auth.org import CurrentOrg
from app.schemas.documents import Document, DocumentList, DocumentUploadResponse
from app.schemas.errors import ORG_ERRORS, error_responses
from app.schemas.extractions import DocumentExtraction
from app.services import documents as documents_service
from app.services.documents import DocumentsInternalError, SqlDocumentsDb, Storage
from app.uploads import UploadSlots, read_upload

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/documents", tags=["documents"])

LIST_DEFAULT = 50
LIST_MAX = 100

# The body is read from the stream by `read_upload`, so FastAPI declares none: document it.
_UPLOAD_BODY: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    }
}


def get_documents_db(request: Request) -> SqlDocumentsDb:
    db: SqlDocumentsDb = request.app.state.documents_db
    return db


def get_storage(request: Request) -> Storage:
    storage: Storage | None = request.app.state.storage
    if storage is None:
        # SUPABASE_URL or SUPABASE_PUBLISHABLE_KEY unset (only possible locally).
        log.error("documents.storage_not_configured")
        raise DocumentsInternalError
    return storage


def get_upload_slots(request: Request) -> UploadSlots:
    slots: UploadSlots = request.app.state.upload_slots
    return slots


DocumentsDbDep = Annotated[SqlDocumentsDb, Depends(get_documents_db)]


@router.post(
    "",
    response_model=DocumentUploadResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": DocumentUploadResponse, "description": "Already uploaded (duplicate)"},
        # 408 upload_timeout, 409 upload_in_progress / upload_incomplete, 413 file_too_large,
        # 415 by type,
        # 422 invalid_request / invalid_filename / empty_file / upload_mismatch,
        # 429 daily_limit_reached, 503 busy / storage_unavailable, 500 internal_error.
        **error_responses(*ORG_ERRORS, 408, 409, 413, 415, 422, 429, 500),
    },
    openapi_extra=_UPLOAD_BODY,
)
async def upload_document(
    request: Request,
    response: Response,
    ctx: CurrentOrg,
    db: DocumentsDbDep,
    storage: Annotated[Storage, Depends(get_storage)],
    slots: Annotated[UploadSlots, Depends(get_upload_slots)],
) -> DocumentUploadResponse:
    """Uploads one purchase order file (multipart field `file`, at most 20 MB).

    201 with the new document, or 200 with the existing one when this organization already
    has the same file. Any member role may upload.
    """
    async with slots.hold(ctx.user.user_id):
        upload = await read_upload(
            content_type=request.headers.get("content-type"),
            content_length=request.headers.get("content-length"),
            chunks=request.stream(),
        )
        result = await documents_service.upload_document(
            user=ctx.user,
            org_id=ctx.org_id,
            upload=upload,
            db=db,
            storage=storage,
            daily_limit=request.app.state.settings.daily_limit_per_org,
        )
    if not result.created:
        response.status_code = status.HTTP_200_OK
    return result.document


@router.get("", response_model=DocumentList, responses=error_responses(*ORG_ERRORS, 500))
async def list_documents(
    ctx: CurrentOrg,
    db: DocumentsDbDep,
    limit: Annotated[int, Query(ge=1, le=LIST_MAX)] = LIST_DEFAULT,
) -> DocumentList:
    """The organization's documents, newest first (another member's pending upload hidden)."""
    return DocumentList(documents=await db.list_documents(ctx.user, ctx.org_id, limit))


@router.get("/{document_id}", response_model=Document, responses=error_responses(*ORG_ERRORS, 500))
async def get_document(ctx: CurrentOrg, db: DocumentsDbDep, document_id: UUID) -> Document:
    """One document of the active organization; 404 if it isn't one the caller can see."""
    return await db.get(ctx.user, ctx.org_id, document_id)


@router.get(
    "/{document_id}/extraction",
    response_model=DocumentExtraction,
    responses=error_responses(*ORG_ERRORS, 500),
)
async def get_document_extraction(
    ctx: CurrentOrg, db: DocumentsDbDep, document_id: UUID
) -> DocumentExtraction:
    """The document's extraction: the succeeded one, else the newest (running or failed).

    404 `document_not_found` if the caller can't see the document, `extraction_not_found` if
    it has none yet. Any member role. Never the model's raw output, costs or tokens.
    """
    return await db.get_extraction(ctx.user, ctx.org_id, document_id)
