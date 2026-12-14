"""Documents: upload (register -> storage -> confirm), read and list (M1 PR 13, plan D5).

Every query runs as the caller under RLS (`run_as_user`). Storage I/O happens between two
short transactions, never inside one (ADR 0003: po_api's 15 s idle-in-transaction limit).
Database errors: the SQLSTATEs our functions raise on purpose are mapped one by one; every
other code is a generic 500, logged with the SQLSTATE only (a message can quote values).
"""

import math
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

import structlog
from sqlalchemy.exc import DBAPIError

from app.db import sqlstate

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
