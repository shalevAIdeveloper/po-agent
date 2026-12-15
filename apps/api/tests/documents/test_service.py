"""The documents service (M1 PR 13 T6, plan D5 / D1.2 / D7)."""

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from typing import Any, cast
from uuid import UUID

import pytest
import structlog
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError

from app.auth.jwt import VerifiedToken
from app.schemas.documents import Document, DocumentStatus
from app.services.documents import (
    ConfirmResult,
    DocumentServiceError,
    DocumentsInternalError,
    Op,
    Registration,
    SqlDocumentsDb,
    UploadResult,
    map_db_error,
    seconds_to_utc_midnight,
    upload_document,
)
from app.storage import ObjectExistsError, StorageError
from app.uploads import ReceivedUpload

MESSAGE_CANARY = "db-message-canary-5521 secret-value"


class _OrigError(Exception):
    def __init__(self, sqlstate: str) -> None:
        super().__init__(MESSAGE_CANARY)
        self.sqlstate = sqlstate


def db_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("select private.register_document(...)", {}, _OrigError(sqlstate))


NOON = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)


# --- mapped codes -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sqlstate", "op", "expected"),
    [
        ("P0400", "register", (422, "invalid_request", None)),
        ("P0400", "confirm", (422, "invalid_request", None)),
        ("P0403", "register", (404, "organization_not_found", None)),
        ("P0403", "confirm", (404, "document_not_found", None)),
        ("P0409", "confirm", (409, "upload_incomplete", 2)),
        ("P0429", "register", (429, "daily_limit_reached", 12 * 3600)),
    ],
)
def test_mapped_sqlstate(sqlstate: str, op: Op, expected: tuple[int, str, int | None]) -> None:
    mapped = map_db_error(db_error(sqlstate), op=op, now=NOON)
    assert isinstance(mapped, DocumentServiceError)
    assert (mapped.status, mapped.code, mapped.retry_after) == expected


def test_p0425_is_internal_and_logged_as_our_bug() -> None:
    with structlog.testing.capture_logs() as logs:
        mapped = map_db_error(db_error("P0425"), op="register", now=NOON)
    assert isinstance(mapped, DocumentsInternalError)
    assert logs == [{"event": "documents.db_error", "log_level": "error", "sqlstate": "P0425"}]


# --- native codes: every one is a generic 500 ---------------------------------------------


@pytest.mark.parametrize(
    "sqlstate",
    ["22023", "22P02", "42501", "42883", "55000", "25001", "53400", "23505", "23514", "XX000"],
)
def test_native_sqlstate_is_500_generic(sqlstate: str) -> None:
    with structlog.testing.capture_logs() as logs:
        mapped = map_db_error(db_error(sqlstate), op="register", now=NOON)
    assert isinstance(mapped, DocumentsInternalError)
    assert mapped.status == 500 and mapped.code == "internal_error"
    assert MESSAGE_CANARY not in repr(logs) + str(mapped) + repr(mapped)
    assert logs == [{"event": "documents.db_error", "log_level": "error", "sqlstate": sqlstate}]


def test_missing_sqlstate_is_500() -> None:
    error = DBAPIError("select 1", {}, Exception(MESSAGE_CANARY))
    with structlog.testing.capture_logs() as logs:
        mapped = map_db_error(error, op="read", now=NOON)
    assert isinstance(mapped, DocumentsInternalError)
    assert MESSAGE_CANARY not in repr(logs)


# --- Retry-After for the daily cap --------------------------------------------------------


@pytest.mark.parametrize(
    ("now", "seconds"),
    [
        (datetime(2026, 12, 14, 0, 0, tzinfo=UTC), 86400),
        (datetime(2026, 12, 14, 23, 59, 59, tzinfo=UTC), 1),
        (datetime(2026, 12, 14, 23, 59, 59, 500000, tzinfo=UTC), 1),
        # Rounded up: 1.5 s left is 2, not 1.
        (datetime(2026, 12, 14, 23, 59, 58, 500000, tzinfo=UTC), 2),
        # Another timezone: 01:00 at UTC+3 is 22:00 UTC, two hours to UTC midnight.
        (datetime(2026, 12, 15, 1, 0, tzinfo=timezone(timedelta(hours=3))), 7200),
        (NOON, 43200),
    ],
)
def test_seconds_to_utc_midnight(now: datetime, seconds: int) -> None:
    assert seconds_to_utc_midnight(now) == seconds


# --- the upload flow (D1.2, D5, D7) -------------------------------------------------------

ORG = UUID("11111111-1111-4111-8111-111111111111")
DOC = UUID("22222222-2222-4222-8222-222222222222")
USER = UUID("33333333-3333-4333-8333-333333333333")
TOKEN = "caller-jwt-canary-0002"
PDF = b"%PDF-1.7 content"
STREAMED_SHA = hashlib.sha256(PDF).hexdigest()
OBJECT_SHA = "f" * 64


def caller(token: str | None = TOKEN) -> VerifiedToken:
    return VerifiedToken(
        user_id=USER,
        claims={"sub": str(USER), "role": "authenticated"},
        token=SecretStr(token) if token is not None else None,
    )


def received_upload() -> ReceivedUpload:
    return ReceivedUpload(
        data=PDF,
        filename="po.pdf",
        sha256=STREAMED_SHA,
        size=len(PDF),
        kind="pdf",
        mime="application/pdf",
    )


def document(status: DocumentStatus = "received", error_code: str | None = None) -> Document:
    return Document(
        id=DOC,
        status=status,
        error_code=error_code,
        mime="application/pdf",
        size_bytes=len(PDF),
        original_filename="po.pdf",
        page_count=None,
        source="upload",
        received_at=NOON,
        created_at=NOON,
        updated_at=NOON,
    )


@dataclass
class FakeDb:
    registration: Registration
    existing: Document | None = None
    confirm_result: ConfirmResult = field(
        default_factory=lambda: ConfirmResult(status="received", error_code=None)
    )
    confirmed_with: list[str] = field(default_factory=list)
    limits: list[int] = field(default_factory=list)

    async def register(
        self, user: VerifiedToken, org_id: UUID, upload: ReceivedUpload, daily_limit: int
    ) -> tuple[Registration, Document | None]:
        self.limits.append(daily_limit)
        return self.registration, self.existing

    async def confirm(
        self, user: VerifiedToken, org_id: UUID, document_id: UUID, object_sha256: str
    ) -> tuple[ConfirmResult, Document | None]:
        self.confirmed_with.append(object_sha256)
        # Like SqlDocumentsDb.confirm: the row is fetched whatever the outcome.
        result = self.confirm_result
        return result, document(cast(DocumentStatus, result.status), result.error_code)


@dataclass
class FakeStorage:
    upload_error: Exception | None = None
    read_back: str | Exception = OBJECT_SHA
    calls: list[str] = field(default_factory=list)
    tokens: list[str] = field(default_factory=list)

    async def upload(
        self,
        *,
        token: str,
        org_id: UUID,
        document_id: UUID,
        storage_path: str,
        data: bytes,
        mime: str,
    ) -> None:
        self.calls.append("upload")
        self.tokens.append(token)
        assert storage_path == f"{org_id}/{document_id}/original"
        if self.upload_error is not None:
            raise self.upload_error

    async def read_back_sha256(
        self, *, token: str, org_id: UUID, document_id: UUID, storage_path: str
    ) -> str:
        self.calls.append("read_back")
        if isinstance(self.read_back, Exception):
            raise self.read_back
        return self.read_back


def pending(duplicate: bool = False) -> Registration:
    return Registration(document_id=DOC, duplicate=duplicate, status="awaiting_upload")


async def run_upload(
    db: FakeDb, storage: FakeStorage, user: VerifiedToken | None = None
) -> UploadResult:
    return await upload_document(
        user=user or caller(),
        org_id=ORG,
        upload=received_upload(),
        db=db,
        storage=storage,
        daily_limit=7,
    )


async def test_fresh_upload_confirms_with_streamed_sha() -> None:
    db, storage = FakeDb(pending()), FakeStorage()
    result = await run_upload(db, storage)
    assert result.created is True and result.document.duplicate is False
    assert result.document.id == DOC and result.document.status == "received"
    assert storage.calls == ["upload"] and storage.tokens == [TOKEN]
    assert db.confirmed_with == [STREAMED_SHA]


async def test_already_exists_reads_back_before_confirm() -> None:
    db, storage = (
        FakeDb(pending()),
        FakeStorage(upload_error=ObjectExistsError(), read_back=STREAMED_SHA),
    )
    result = await run_upload(db, storage)
    assert storage.calls == ["upload", "read_back"]
    assert db.confirmed_with == [STREAMED_SHA]
    assert result.created is True


async def test_read_back_mismatch_confirms_with_object_sha() -> None:
    db = FakeDb(pending(), confirm_result=ConfirmResult("failed", "upload_mismatch"))
    storage = FakeStorage(upload_error=ObjectExistsError(), read_back=OBJECT_SHA)
    with pytest.raises(DocumentServiceError) as caught:
        await run_upload(db, storage)
    # The object's hash, not the streamed one, decides (sec M2, PR 10).
    assert db.confirmed_with == [OBJECT_SHA]
    assert (caught.value.status, caught.value.code) == (422, "upload_mismatch")


async def test_read_back_refused_is_upload_incomplete() -> None:
    db = FakeDb(pending())
    storage = FakeStorage(
        upload_error=ObjectExistsError(), read_back=StorageError(409, "upload_incomplete")
    )
    with pytest.raises(DocumentServiceError) as caught:
        await run_upload(db, storage)
    assert (caught.value.status, caught.value.code) == (409, "upload_incomplete")
    assert caught.value.retry_after == 2
    assert db.confirmed_with == []


async def test_storage_unavailable_leaves_document_pending() -> None:
    db = FakeDb(pending())
    storage = FakeStorage(upload_error=StorageError(503, "storage_unavailable", retry_after=5))
    with pytest.raises(DocumentServiceError) as caught:
        await run_upload(db, storage)
    assert (caught.value.status, caught.value.code, caught.value.retry_after) == (
        503,
        "storage_unavailable",
        5,
    )
    assert db.confirmed_with == []


async def test_upload_in_progress_has_no_document_id() -> None:
    db, storage = FakeDb(pending(duplicate=True)), FakeStorage()
    with pytest.raises(DocumentServiceError) as caught:
        await run_upload(db, storage)
    assert (caught.value.status, caught.value.code) == (409, "upload_in_progress")
    assert str(DOC) not in str(caught.value) + repr(caught.value) + repr(vars(caught.value))
    assert storage.calls == []


async def test_duplicate_returns_existing_with_200() -> None:
    db = FakeDb(Registration(DOC, True, "extracted"), existing=document("extracted"))
    storage = FakeStorage()
    result = await run_upload(db, storage)
    assert result.created is False and result.document.duplicate is True
    assert result.document.status == "extracted"
    assert storage.calls == [] and db.confirmed_with == []


async def test_duplicate_of_failed_returns_its_error() -> None:
    db = FakeDb(Registration(DOC, True, "failed"), existing=document("failed", "upload_mismatch"))
    result = await run_upload(db, FakeStorage())
    assert (result.document.status, result.document.error_code) == ("failed", "upload_mismatch")


async def test_duplicate_not_visible_is_internal() -> None:
    db = FakeDb(Registration(DOC, True, "received"), existing=None)
    with pytest.raises(DocumentsInternalError):
        await run_upload(db, FakeStorage())


async def test_confirm_with_unexpected_status_is_internal() -> None:
    db = FakeDb(pending(), confirm_result=ConfirmResult("failed", "parse_failed"))
    with pytest.raises(DocumentsInternalError):
        await run_upload(db, FakeStorage())


async def test_missing_token_is_internal_before_any_io() -> None:
    db, storage = FakeDb(pending()), FakeStorage()
    with pytest.raises(DocumentsInternalError):
        await run_upload(db, storage, caller(token=None))
    assert storage.calls == [] and db.limits == []


async def test_daily_limit_passed_from_settings() -> None:
    db = FakeDb(pending())
    await run_upload(db, FakeStorage())
    assert db.limits == [7]


# --- the SQL-backed layer: one transaction per call, never around storage I/O -------------


class FakeRow:
    def __init__(self, **values: object) -> None:
        self.__dict__.update(values)
        self._mapping = values


class FakeResult:
    def __init__(self, rows: list[FakeRow]) -> None:
        self._rows = rows

    def one(self) -> FakeRow:
        assert len(self._rows) == 1
        return self._rows[0]

    def __iter__(self) -> Iterator[FakeRow]:
        return iter(self._rows)

    def one_or_none(self) -> FakeRow | None:
        return self._rows[0] if self._rows else None


def document_row(status: DocumentStatus = "received") -> FakeRow:
    return FakeRow(**document(status).model_dump())


class FakeSession:
    """Answers the three statements the layer sends; records each one."""

    def __init__(self, register: FakeRow, confirm: FakeRow, doc: FakeRow | None) -> None:
        self.answers = {"register_document": register, "confirm_upload": confirm}
        self.doc = doc
        self.sent: list[tuple[str, dict[str, object]]] = []

    async def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
        sql = str(statement)
        self.sent.append((sql, params))
        for name, row in self.answers.items():
            if f"private.{name}(" in sql:
                return FakeResult([row])
        assert "from public.documents d" in sql
        return FakeResult([self.doc] if self.doc is not None else [])


class Transactions:
    """A `run_as_user` stand-in: counts transactions and knows whether one is open."""

    def __init__(self, session: FakeSession, error: DBAPIError | None = None) -> None:
        self.session = session
        self.error = error
        self.open = False
        self.count = 0

    async def __call__(self, claims: object, work: Any) -> Any:
        if self.error is not None:
            raise self.error
        self.count += 1
        self.open = True
        try:
            return await work(self.session)
        finally:
            self.open = False


class GuardedStorage(FakeStorage):
    def __init__(self, transactions: Transactions, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.transactions = transactions

    async def upload(self, **kwargs: Any) -> None:
        assert not self.transactions.open, "storage called inside a transaction"
        await super().upload(**kwargs)

    async def read_back_sha256(self, **kwargs: Any) -> str:
        assert not self.transactions.open, "storage called inside a transaction"
        return await super().read_back_sha256(**kwargs)


def sql_db(
    register: FakeRow | None = None, confirm: FakeRow | None = None, error: DBAPIError | None = None
) -> tuple[SqlDocumentsDb, Transactions]:
    session = FakeSession(
        register
        or FakeRow(document_id=DOC, duplicate=False, status="awaiting_upload", error_code=None),
        confirm or FakeRow(status="received", error_code=None),
        document_row(),
    )
    transactions = Transactions(session, error)
    return SqlDocumentsDb(run=transactions, clock=lambda: NOON), transactions


async def test_no_storage_io_inside_a_transaction() -> None:
    db, transactions = sql_db()
    storage = GuardedStorage(transactions, upload_error=ObjectExistsError(), read_back=STREAMED_SHA)
    result = await upload_document(
        user=caller(),
        org_id=ORG,
        upload=received_upload(),
        db=db,
        storage=storage,
        daily_limit=7,
    )
    assert result.created is True
    assert storage.calls == ["upload", "read_back"]
    assert transactions.count == 2  # register, then confirm: two short transactions


async def test_register_and_confirm_send_the_right_values() -> None:
    db, transactions = sql_db()
    await upload_document(
        user=caller(),
        org_id=ORG,
        upload=received_upload(),
        db=db,
        storage=GuardedStorage(transactions),
        daily_limit=7,
    )
    sent = transactions.session.sent
    register = next(params for sql, params in sent if "register_document" in sql)
    assert register == {
        "org_id": ORG,
        "sha256": STREAMED_SHA,
        "mime": "application/pdf",
        "size": len(PDF),
        "filename": "po.pdf",
        "daily_limit": 7,
    }
    confirm = next(params for sql, params in sent if "confirm_upload" in sql)
    assert confirm == {"org_id": ORG, "document_id": DOC, "object_sha256": STREAMED_SHA}


@pytest.mark.parametrize(
    ("sqlstate", "expected"),
    [("P0403", (404, "organization_not_found")), ("P0429", (429, "daily_limit_reached"))],
)
async def test_register_errors_are_mapped(sqlstate: str, expected: tuple[int, str]) -> None:
    db, _ = sql_db(error=db_error(sqlstate))
    with pytest.raises(DocumentServiceError) as caught:
        await db.register(caller(), ORG, received_upload(), 7)
    assert (caught.value.status, caught.value.code) == expected


async def test_confirm_p0403_is_document_not_found() -> None:
    db, _ = sql_db(error=db_error("P0403"))
    with pytest.raises(DocumentServiceError) as caught:
        await db.confirm(caller(), ORG, DOC, STREAMED_SHA)
    assert (caught.value.status, caught.value.code) == (404, "document_not_found")


async def test_native_error_through_the_layer_is_internal() -> None:
    db, _ = sql_db(error=db_error("55000"))
    with pytest.raises(DocumentsInternalError):
        await db.confirm(caller(), ORG, DOC, STREAMED_SHA)


async def test_duplicate_is_read_in_the_register_transaction() -> None:
    db, transactions = sql_db(
        register=FakeRow(document_id=DOC, duplicate=True, status="received", error_code=None)
    )
    registration, existing = await db.register(caller(), ORG, received_upload(), 7)
    assert registration.duplicate and existing is not None and existing.id == DOC
    assert transactions.count == 1


async def test_pending_duplicate_is_not_read() -> None:
    db, transactions = sql_db(
        register=FakeRow(document_id=DOC, duplicate=True, status="awaiting_upload", error_code=None)
    )
    _registration, existing = await db.register(caller(), ORG, received_upload(), 7)
    assert existing is None
    assert not any("from public.documents d" in sql for sql, _ in transactions.session.sent)


async def test_get_of_invisible_document_is_404() -> None:
    db, transactions = sql_db()
    transactions.session.doc = None
    with pytest.raises(DocumentServiceError) as caught:
        await db.get(caller(), ORG, DOC)
    assert (caught.value.status, caught.value.code) == (404, "document_not_found")


async def test_list_passes_the_limit_and_scopes_by_org() -> None:
    db, transactions = sql_db()
    documents = await db.list_documents(caller(), ORG, 25)
    assert [d.id for d in documents] == [DOC]
    sql, params = transactions.session.sent[-1]
    assert params == {"org_id": ORG, "limit": 25}
    assert "where d.org_id = :org_id" in sql and "order by d.created_at desc" in sql
