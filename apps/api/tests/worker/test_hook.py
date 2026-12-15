"""The hook's statement gate and session (M1-EXTRA-COMMIT, PR 14 plan D1).

The real-DB proof that nothing a hook writes outlives the fenced transaction is
test_extra_hook_integration.py; here: what the factory refuses and what a session offers.
"""

import importlib
import pkgutil
from typing import Any

import pytest
from sqlalchemy import select, text

import app
from app.worker import hook
from app.worker.hook import (
    HookSession,
    HookSessionClosedError,
    HookStatement,
    hook_statement,
)

REFUSED = [
    "COMMIT",
    " commit",
    "CoMmIt",
    "END",
    "ROLLBACK",
    "COMMIT AND CHAIN",
    "ABORT",
    "BEGIN",
    "START TRANSACTION",
    "SAVEPOINT x",
    "RELEASE SAVEPOINT sa_savepoint_1",
    "ROLLBACK TO SAVEPOINT sa_savepoint_1",
    "PREPARE TRANSACTION 'x'",
    "CALL public.p()",
    "DO $$ begin commit; end $$",
    "SET ROLE postgres",
    "RESET ROLE",
    "delete from public.extractions",
    "/* x */ commit",
    "/* x */ select 1",
    "select 1 -- x",
    "select 1; commit",
    "update public.documents set page_count = 7; commit",
    "select 1;",
    "select pg_catalog.set_config('po.worker_org_id', 'x', false)",
    "select SET_CONFIG('a', 'b', true)",
    "with x as (select pg_catalog.set_config('a', 'b', false)) select 1",
    "select pg_advisory_lock(1)",
    "select pg_try_advisory_xact_lock(1)",
    "select dblink_exec('x', 'commit')",
    "select pg_terminate_backend(1)",
    "select pg_cancel_backend(1)",
    "",
    "   ",
    "selectx 1",
    "updated",
    # `sec` PR 14 M-1: settings, quoting, other tables, locks and side effects.
    "update pg_catalog.pg_settings set setting = :o where name = 'po.worker_org_id'",
    "update public.documents d set page_count = 1 from pg_catalog.pg_settings s",
    "select U&\"set\\005fconfig\"('role', 'x', true)",
    'select U&"pg_\\0061dvisory_xact_lock"(1)',
    "select \"set_config\"('a', 'b', true)",
    "with x as (delete from public.llm_calls returning 1) select 1",
    "with s as (select 1 as v) select v from s",
    "insert into public.extractions (org_id) values (:org)",
    "INSERT  INTO public.llm_calls (org_id) values (:org)",
    "update public.jobs j set attempts = 0",
    "update public.llm_calls c set fenced = false",
    "select pg_catalog.lo_create(0)",
    "select lo_import(:p)",
    "select pg_notify('a', 'b')",
    "select pg_sleep(20)",
    "select 1 from public.jobs j for update",
    "select 1 from public.jobs j for no key update",
    "select 1 from public.jobs j for share",
    "select current_setting('po.worker_org_id')",
    "select $$x$$",
    "select e'\\x41'",
    "update public.documents d set page_count = 1 returning d.id",
    "select * into temp t from public.documents",
    "select 1 from information_schema.tables",
]

ALLOWED = [
    "select 1",
    "  select 1",
    "\n\tSELECT 1",
    "update public.documents d set page_count = :n where d.id = :doc",
    "UPDATE public.extractions e set updated_at = pg_catalog.now() where e.id = :id",
    "update public.extractions e set cost_usd = s.c from (select sum(c.cost_usd) as c,"
    " pg_catalog.bool_or(c.cost_usd is null) as u from public.llm_calls c) s",
]


@pytest.mark.parametrize("sql", REFUSED, ids=repr)
def test_the_factory_refuses_anything_but_one_data_statement(sql: str) -> None:
    with pytest.raises(ValueError) as error:
        hook_statement(sql)
    assert sql.strip() == "" or sql not in str(error.value)  # fixed text, no SQL echoed


@pytest.mark.parametrize("sql", ALLOWED, ids=repr)
def test_the_factory_accepts_data_statements(sql: str) -> None:
    statement = hook_statement(sql)
    assert type(statement) is HookStatement
    assert statement.sql == sql


@pytest.mark.parametrize("value", [None, 1, b"select 1", text("select 1")], ids=repr)
def test_the_factory_takes_only_a_string(value: Any) -> None:
    with pytest.raises(TypeError):
        hook_statement(value)


def test_a_hook_statement_is_built_only_by_the_factory_and_is_immutable() -> None:
    with pytest.raises(TypeError):
        HookStatement("commit", text("commit"), _factory=object())
    statement = hook_statement("select 1")
    with pytest.raises(AttributeError):
        statement._clause = text("commit")  # type: ignore[misc]
    with pytest.raises(AttributeError):
        statement.extra = 1  # type: ignore[attr-defined]


class _Conn:
    def __init__(self) -> None:
        self.calls: list[Any] = []

    async def execute(self, clause: Any, params: Any) -> Any:
        self.calls.append((clause, params))

        class _Result:
            rowcount = 1
            returns_rows = False

        return _Result()


@pytest.mark.parametrize(
    "statement",
    ["commit", text("commit"), select(1), object()],
    ids=["str", "text", "select", "obj"],
)
async def test_a_session_runs_only_hook_statements(statement: Any) -> None:
    conn = _Conn()
    session = HookSession(conn)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        await session.execute(statement)
    assert conn.calls == []


async def test_a_session_runs_a_hook_statement_with_its_params() -> None:
    conn = _Conn()
    statement = hook_statement("update public.documents d set page_count = :n where d.id = :d")
    session = HookSession(conn)  # type: ignore[arg-type]

    result = await session.execute(statement, {"n": 7, "d": 1})

    assert (result.rowcount, list(result.rows)) == (1, [])
    assert conn.calls == [(statement._clause, {"n": 7, "d": 1})]


async def test_a_closed_session_refuses_everything() -> None:
    conn = _Conn()
    session = HookSession(conn)  # type: ignore[arg-type]
    session._close()
    with pytest.raises(HookSessionClosedError):
        await session.execute(hook_statement("select 1"))
    assert conn.calls == []


@pytest.mark.parametrize(
    "name",
    ["commit", "rollback", "begin", "begin_nested", "close", "connection", "invalidate", "conn"],
)
def test_a_session_has_no_transaction_control_or_connection(name: str) -> None:
    session = HookSession(_Conn())  # type: ignore[arg-type]
    assert not hasattr(session, name)
    with pytest.raises(AttributeError):
        setattr(session, name, None)


def test_every_hook_statement_in_app_passes_the_rules_again() -> None:
    found: list[HookStatement] = []
    for module_info in pkgutil.walk_packages(app.__path__, "app."):
        module = importlib.import_module(module_info.name)
        found.extend(v for v in vars(module).values() if type(v) is HookStatement)
    for statement in found:
        hook.validate_hook_sql(statement.sql)
