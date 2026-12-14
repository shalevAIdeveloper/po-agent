"""The documents service (M1 PR 13 T6, plan D5 / D1.2 / D7)."""

from datetime import UTC, datetime

import pytest
import structlog
from sqlalchemy.exc import DBAPIError

from app.services.documents import (
    DocumentServiceError,
    DocumentsInternalError,
    map_db_error,
    seconds_to_utc_midnight,
)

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
def test_mapped_sqlstate(sqlstate: str, op: str, expected: tuple[int, str, int | None]) -> None:
    mapped = map_db_error(db_error(sqlstate), op=op, now=NOON)  # type: ignore[arg-type]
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
        (NOON, 43200),
    ],
)
def test_seconds_to_utc_midnight(now: datetime, seconds: int) -> None:
    assert seconds_to_utc_midnight(now) == seconds
