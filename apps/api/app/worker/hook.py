"""The extra hook's only door to the database (M1-EXTRA-COMMIT, PR 14 plan D1, Q-PR14-1).

A hook runs inside the fenced transaction. If it could end that transaction (a SQL
`COMMIT` / `END`, or `Connection.commit()`), its writes before the commit would outlive
the fence next to a run that then stops. A savepoint does not prevent that: PostgreSQL
has no per-savepoint commit, a SQL `COMMIT` inside one ends the outer transaction, and
SQLAlchemy keeps reporting `in_transaction()` afterwards (probe P2). So a hook never gets
the connection:

- it gets a `HookSession`, whose only method is `execute`;
- `execute` takes only a `HookStatement`, which only `hook_statement()` builds, from fixed
  text, at import time;
- `hook_statement()` accepts one data statement (insert, update, select or with) and
  refuses `;`, comments and the functions that change session state or other sessions;
- the session is dead once the hook returns, so a kept reference can't write later.

The asyncpg dialect prepares every statement, so a statement can't carry a second command
either (probe P2 d). The queue still runs the hook in a savepoint (containment) and checks
the transaction id before and after it (detection), see `queue._run_extra`.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.sql.elements import TextClause

_ALLOWED_START: Final = re.compile(r"(insert\s+into|update|select|with)\b", re.IGNORECASE)
_FORBIDDEN_TEXT: Final = (";", "--", "/*")
_FORBIDDEN_FUNCTIONS: Final = re.compile(
    r"set_config|advisory|dblink|pg_terminate|pg_cancel", re.IGNORECASE
)

# Only this module can build a HookStatement: the constructor checks for this object.
_FACTORY: Final = object()


class HookStatement:
    """One data statement a hook may run, validated by `hook_statement()`."""

    __slots__ = ("_clause", "_sql")

    def __init__(self, sql: str, clause: TextClause, *, _factory: object) -> None:
        if _factory is not _FACTORY:
            raise TypeError("build a HookStatement with hook_statement()")
        self._sql = sql
        self._clause = clause

    @property
    def sql(self) -> str:
        return self._sql

    def __setattr__(self, name: str, value: object) -> None:
        if hasattr(self, "_clause"):
            raise AttributeError("a HookStatement is immutable")
        object.__setattr__(self, name, value)

    def __repr__(self) -> str:
        return f"HookStatement({self._sql!r})"


def validate_hook_sql(sql: str) -> None:
    """Refuses anything but one data statement (fixed messages, no SQL echoed)."""
    if not isinstance(sql, str):
        raise TypeError("hook SQL is a string")
    if any(token in sql for token in _FORBIDDEN_TEXT):
        raise ValueError("hook SQL has no ';' and no comments")
    if not _ALLOWED_START.match(sql.lstrip()):
        raise ValueError("hook SQL starts with insert into, update, select or with")
    if _FORBIDDEN_FUNCTIONS.search(sql):
        raise ValueError("hook SQL calls a forbidden function")


def hook_statement(sql: str) -> HookStatement:
    """The only way to build a HookStatement. Call it at import time, on a constant."""
    validate_hook_sql(sql)
    return HookStatement(sql, text(sql), _factory=_FACTORY)


@dataclass(frozen=True)
class HookResult:
    rowcount: int
    rows: Sequence[Row[Any]]


class HookSessionClosedError(Exception):
    """A hook kept its session and used it after it returned."""


class HookSession:
    """What a hook gets instead of the connection: `execute` only, while the hook runs.

    No commit, rollback, begin, savepoint, close or connection access: a hook can't end or
    leave the fenced transaction. (A Python object can't hide its state from code that
    goes looking; this guards against mistakes, and `sec` reviews every hook.)
    """

    __slots__ = ("__conn", "__open")

    def __init__(self, conn: AsyncConnection) -> None:
        self.__conn = conn
        self.__open = True

    async def execute(
        self, statement: HookStatement, params: Mapping[str, object] | None = None
    ) -> HookResult:
        if not self.__open:
            raise HookSessionClosedError("the hook has returned")
        if type(statement) is not HookStatement:
            raise TypeError("a hook runs only HookStatements")
        result = await self.__conn.execute(statement._clause, dict(params or {}))
        rows: Sequence[Row[Any]] = result.all() if result.returns_rows else ()
        return HookResult(rowcount=result.rowcount, rows=rows)

    def _close(self) -> None:
        self.__open = False
