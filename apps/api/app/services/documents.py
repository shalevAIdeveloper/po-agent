"""Documents: upload (register -> storage -> confirm), read and list (M1 PR 13, plan D5).

Every query runs as the caller under RLS (`run_as_user`). Storage I/O happens between two
short transactions, never inside one (ADR 0003: po_api's 15 s idle-in-transaction limit).
Database errors: the SQLSTATEs our functions raise on purpose are mapped one by one; every
other code is a generic 500, logged with the SQLSTATE only (a message can quote values).
"""

import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Protocol, cast
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import VerifiedToken
from app.db import run_as_user, sqlstate
from app.schemas.documents import Document, DocumentUploadResponse
from app.schemas.extractions import DocumentExtraction
from app.services import extractions
from app.storage import ObjectExistsError, StorageError
from app.uploads import ReceivedUpload

log = structlog.get_logger(__name__)

Op = Literal["register", "confirm", "read"]

UPLOAD_INCOMPLETE_RETRY_AFTER_SECONDS: Final = 2


class DocumentServiceError(Exception):
    """A client-facing refusal: an HTTP status and a stable code, never data."""

    def __init__(self, status: int, code: str, *, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


class DocumentsInternalError(Exception):
    """A database error we did not raise on purpose: 500 `internal_error`, no detail."""

    status = 500
    code = "internal_error"

    def __init__(self) -> None:
        super().__init__(self.code)


def seconds_to_utc_midnight(now: datetime) -> int:
    """Retry-After for the daily cap: the count restarts at the next UTC midnight."""
    now = now.astimezone(UTC)
    midnight = datetime(now.year, now.month, now.day, tzinfo=UTC) + timedelta(days=1)
    return max(1, math.ceil((midnight - now).total_seconds()))


def map_db_error(error: DBAPIError, *, op: Op, now: datetime) -> Exception:
    """The exception to raise for a database error of `op`. Never carries the message."""
    code = sqlstate(error)
    if code == "P0400":
        return DocumentServiceError(422, "invalid_request")
    if code == "P0403":
        # Not a member, or not their document: the same answer as "doesn't exist".
        missing = "organization_not_found" if op == "register" else "document_not_found"
        return DocumentServiceError(404, missing)
    if code == "P0409":
        return DocumentServiceError(
            409, "upload_incomplete", retry_after=UPLOAD_INCOMPLETE_RETRY_AFTER_SECONDS
        )
    if code == "P0429":
        return DocumentServiceError(
            429, "daily_limit_reached", retry_after=seconds_to_utc_midnight(now)
        )
    # P0425 (wrong isolation: our bug) and every native code.
    log.error("documents.db_error", sqlstate=code)
    return DocumentsInternalError()


# --- the database side --------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Registration:
    """`register_document`'s answer. `duplicate` with `awaiting_upload` is another
    member's upload in progress; without `duplicate`, the caller's own pending row."""

    document_id: UUID
    duplicate: bool
    status: str


@dataclass(frozen=True, slots=True)
class ConfirmResult:
    status: str
    error_code: str | None


class DocumentsDb(Protocol):
    async def register(
        self, user: VerifiedToken, org_id: UUID, upload: ReceivedUpload, daily_limit: int
    ) -> tuple[Registration, Document | None]: ...

    async def confirm(
        self, user: VerifiedToken, org_id: UUID, document_id: UUID, object_sha256: str
    ) -> tuple[ConfirmResult, Document | None]: ...


class Storage(Protocol):
    async def upload(
        self,
        *,
        token: str,
        org_id: UUID,
        document_id: UUID,
        storage_path: str,
        data: bytes,
        mime: str,
    ) -> None: ...

    async def read_back_sha256(
        self, *, token: str, org_id: UUID, document_id: UUID, storage_path: str
    ) -> str: ...


Run = Callable[[Mapping[str, Any], Callable[[AsyncSession], Awaitable[Any]]], Awaitable[Any]]

_REGISTER = text(
    "select r.document_id, r.duplicate, r.status, r.error_code"
    " from private.register_document(:org_id, :sha256, :mime, :size, :filename, :daily_limit) r"
)
_CONFIRM = text(
    "select c.status, c.error_code"
    " from private.confirm_upload(:org_id, :document_id, :object_sha256) c"
)
# The columns behind `Document`, in its field order. Members select a column list of
# public.documents (migration 20261220132104, pgTAP 20, ADR 0014): a column added here needs
# a grant in a new migration first, or every member gets 42501.
_COLUMNS = (
    "d.id, d.status, d.error_code, d.mime, d.size_bytes, d.original_filename,"
    " d.page_count, d.source, d.received_at, d.created_at, d.updated_at"
)
_FROM = "from public.documents d"
_SELECT_ONE = text(f"select {_COLUMNS} {_FROM} where d.org_id = :org_id and d.id = :document_id")
_SELECT_PAGE = text(
    f"select {_COLUMNS} {_FROM}"
    " where d.org_id = :org_id order by d.created_at desc, d.id desc limit :limit"
)


async def _fetch(session: AsyncSession, org_id: UUID, document_id: UUID) -> Document | None:
    row = (
        await session.execute(_SELECT_ONE, {"org_id": org_id, "document_id": document_id})
    ).one_or_none()
    return Document.model_validate(row._mapping) if row is not None else None


class SqlDocumentsDb:
    """One short RLS transaction per call (`run_as_user`); errors mapped by `map_db_error`."""

    def __init__(self, run: Run = run_as_user, clock: Callable[[], datetime] | None = None):
        self._run = run
        self._clock = clock or (lambda: datetime.now(UTC))

    async def _call[T](
        self, op: Op, user: VerifiedToken, work: Callable[[AsyncSession], Awaitable[T]]
    ) -> T:
        try:
            return cast(T, await self._run(user.claims, work))
        except DBAPIError as error:
            raise map_db_error(error, op=op, now=self._clock()) from None

    async def register(
        self, user: VerifiedToken, org_id: UUID, upload: ReceivedUpload, daily_limit: int
    ) -> tuple[Registration, Document | None]:
        async def work(session: AsyncSession) -> tuple[Registration, Document | None]:
            row = (
                await session.execute(
                    _REGISTER,
                    {
                        "org_id": org_id,
                        "sha256": upload.sha256,
                        "mime": upload.mime,
                        "size": upload.size,
                        "filename": upload.filename,
                        "daily_limit": daily_limit,
                    },
                )
            ).one()
            registration = Registration(row.document_id, row.duplicate, row.status)
            existing = None
            if registration.duplicate and registration.status != "awaiting_upload":
                existing = await _fetch(session, org_id, registration.document_id)
            return registration, existing

        return await self._call("register", user, work)

    async def confirm(
        self, user: VerifiedToken, org_id: UUID, document_id: UUID, object_sha256: str
    ) -> tuple[ConfirmResult, Document | None]:
        async def work(session: AsyncSession) -> tuple[ConfirmResult, Document | None]:
            row = (
                await session.execute(
                    _CONFIRM,
                    {"org_id": org_id, "document_id": document_id, "object_sha256": object_sha256},
                )
            ).one()
            result = ConfirmResult(row.status, row.error_code)
            confirmed = await _fetch(session, org_id, document_id)
            return result, confirmed

        return await self._call("confirm", user, work)

    async def get(self, user: VerifiedToken, org_id: UUID, document_id: UUID) -> Document:
        async def work(session: AsyncSession) -> Document | None:
            return await _fetch(session, org_id, document_id)

        found = await self._call("read", user, work)
        if found is None:
            raise DocumentServiceError(404, "document_not_found")
        return found

    async def get_extraction(
        self, user: VerifiedToken, org_id: UUID, document_id: UUID
    ) -> DocumentExtraction:
        """The document's succeeded extraction, else its newest (Q-PR14-7). 404
        `document_not_found` when the caller can't see the document, `extraction_not_found`
        when it has none; a stored value that doesn't validate is a 500."""

        async def work(session: AsyncSession) -> tuple[bool, DocumentExtraction | None]:
            if await _fetch(session, org_id, document_id) is None:
                return False, None
            return True, await extractions.fetch_for_document(session, org_id, document_id)

        try:
            visible, found = await self._call("read", user, work)
        except extractions.StoredExtractionInvalidError:
            log.error("documents.stored_extraction_invalid", document_id=str(document_id))
            raise DocumentsInternalError from None
        if not visible:
            raise DocumentServiceError(404, "document_not_found")
        if found is None:
            raise DocumentServiceError(404, "extraction_not_found")
        return found

    async def list_documents(self, user: VerifiedToken, org_id: UUID, limit: int) -> list[Document]:
        async def work(session: AsyncSession) -> list[Document]:
            rows = await session.execute(_SELECT_PAGE, {"org_id": org_id, "limit": limit})
            return [Document.model_validate(row._mapping) for row in rows]

        return await self._call("read", user, work)


# --- the upload flow ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class UploadResult:
    document: DocumentUploadResponse
    created: bool  # 201 when the upload was confirmed now, 200 for a duplicate


async def upload_document(
    *,
    user: VerifiedToken,
    org_id: UUID,
    upload: ReceivedUpload,
    db: DocumentsDb,
    storage: Storage,
    daily_limit: int,
) -> UploadResult:
    """register -> storage (outside any transaction) -> confirm with the object's hash."""
    if user.token is None:
        # get_current_user always sets it: a route without it is our bug.
        log.error("documents.token_missing")
        raise DocumentsInternalError
    token = user.token.get_secret_value()

    registration, existing = await db.register(user, org_id, upload, daily_limit)
    if registration.duplicate:
        if registration.status == "awaiting_upload":
            # Another member's upload in progress: no id, nothing about it (sec L3).
            raise DocumentServiceError(409, "upload_in_progress")
        if existing is None:
            log.error("documents.duplicate_not_visible")
            raise DocumentsInternalError
        return UploadResult(
            DocumentUploadResponse(**existing.model_dump(), duplicate=True), created=False
        )

    document_id = registration.document_id
    path = f"{org_id}/{document_id}/original"
    try:
        try:
            await storage.upload(
                token=token,
                org_id=org_id,
                document_id=document_id,
                storage_path=path,
                data=upload.data,
                mime=upload.mime,
            )
            object_sha256 = upload.sha256  # storage is insert-only: these are our bytes
        except ObjectExistsError:
            # Someone stored an object first: an earlier try of ours, or other bytes put
            # there directly (sec M2). Only its own hash may be confirmed (D1).
            object_sha256 = await storage.read_back_sha256(
                token=token, org_id=org_id, document_id=document_id, storage_path=path
            )
    except StorageError as error:
        if error.code == "upload_incomplete":
            raise DocumentServiceError(
                409, error.code, retry_after=UPLOAD_INCOMPLETE_RETRY_AFTER_SECONDS
            ) from None
        if error.status >= 500 and error.code == "internal_error":
            raise DocumentsInternalError from None
        raise DocumentServiceError(
            error.status, error.code, retry_after=error.retry_after
        ) from None

    result, confirmed = await db.confirm(user, org_id, document_id, object_sha256)
    if result.status == "received" and confirmed is not None:
        return UploadResult(
            DocumentUploadResponse(**confirmed.model_dump(), duplicate=False), created=True
        )
    if result.status == "failed" and result.error_code == "upload_mismatch":
        raise DocumentServiceError(422, "upload_mismatch")
    log.error("documents.confirm_unexpected", status=result.status)
    raise DocumentsInternalError
