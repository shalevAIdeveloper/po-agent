"""check_api_role against the local stack's po_api and po_worker.

INTEGRATION_API_DATABASE_URL and INTEGRATION_WORKER_DATABASE_URL (ci.yml `db` job);
INTEGRATION_DATABASE_URL (postgres) only to add and drop the PUBLIC grants of one test.
"""

import ssl
from typing import Any

import asyncpg
import pytest

from tests.integration_support import require_env
from tools import check_api_role as tool

pytestmark = pytest.mark.integration

SURFACE_CHECKS = (
    "USAGE on schemas: exactly private, public",
    "EXECUTE in every usable schema: exactly private.claim_job (not called)",
    "no privilege on other tables or views",
    "no CREATE on the database or any schema",
)


async def test_local_po_api_passes_every_check() -> None:
    target = tool.parse_target(require_env("INTEGRATION_API_DATABASE_URL"))

    results = {r.name: r for r in await tool.run_checks(target)}

    failing = {name: r.detail for name, r in results.items() if r.status == "FAIL"}
    assert failing == {}
    assert results["no access of its own"].status == "PASS"
    assert results["member of authenticated only (SET, not INHERIT)"].status == "PASS"
    assert results["switch to authenticated (RLS applies)"].status == "PASS"
    assert results["role timeouts"].status == "PASS"
    assert results["local password rejected"].status == "SKIP"
    assert results["TEMP privilege (A4)"].status == "INFO"


async def test_local_po_worker_passes_every_check_of_its_profile() -> None:
    target = tool.parse_target(require_env("INTEGRATION_WORKER_DATABASE_URL"), role="po_worker")

    results = {r.name: r for r in await tool.run_checks(target)}

    failing = {name: r.detail for name, r in results.items() if r.status == "FAIL"}
    assert failing == {}
    statuses = {name: r.status for name, r in results.items()}
    assert statuses == {
        "login": "PASS",
        "current user": "PASS",
        "PostgreSQL >= 16": "PASS",
        "login only: NOINHERIT, no super/bypassrls/createrole/createdb/replication": "PASS",
        "member of no role": "PASS",
        "no access to organizations": "PASS",
        "no access to memberships": "PASS",
        "no access to documents.original_filename": "PASS",
        "no access to documents.sender_email": "PASS",
        "org setting unset at login": "PASS",
        "jobs: 0 rows without the org setting": "PASS",
        "documents: 0 rows without the org setting": "PASS",
        "extractions: 0 rows without the org setting": "PASS",
        "llm_calls: 0 rows without the org setting": "PASS",
        "EXECUTE in public/private: exactly private.claim_job (not called)": "PASS",
        "USAGE on schemas: exactly private, public": "PASS",
        "EXECUTE in every usable schema: exactly private.claim_job (not called)": "PASS",
        "no privilege on other tables or views": "PASS",
        "no CREATE on the database or any schema": "PASS",
        "cannot switch to authenticated": "PASS",
        "role timeouts": "PASS",
        "TEMP privilege (A4)": "INFO",
        "local password rejected": "SKIP",
    }


async def test_anything_granted_to_public_fails_the_worker_surface_checks() -> None:
    """The catalog queries really see a PUBLIC grant (hosted defaults may have one)."""
    # DELETE on by_table: no column form exists, so only has_table_privilege sees it.
    # While it runs, PUBLIC holds CREATE on the database: never run it next to other DB tests.
    worker = tool.parse_target(require_env("INTEGRATION_WORKER_DATABASE_URL"), role="po_worker")
    admin = await asyncpg.connect(require_env("INTEGRATION_DATABASE_URL"))
    # Revoke afterwards only what this test grants (`sec` PR 12 L-4).
    public_had_create = await admin.fetchval(
        "select has_database_privilege('public', current_database(), 'CREATE')"
    )
    if public_had_create:
        await admin.close()
        pytest.fail("PUBLIC already has CREATE on the database: reset the local stack first")
    try:
        await admin.execute(
            """
            drop schema if exists it_worker_surface cascade;
            create schema it_worker_surface;
            create table it_worker_surface.by_table (a integer);
            create table it_worker_surface.by_column (a integer, b integer);
            create table it_worker_surface.ungranted (a integer);
            create view it_worker_surface.by_view as select 1 as a;
            create materialized view it_worker_surface.by_matview as select 1 as a;
            create function it_worker_surface.f(integer, text) returns integer
              language sql as 'select 1';
            grant usage, create on schema it_worker_surface to public;
            grant execute on function it_worker_surface.f(integer, text) to public;
            grant delete on it_worker_surface.by_table to public;
            grant select (b) on it_worker_surface.by_column to public;
            grant select on it_worker_surface.by_view to public;
            grant select on it_worker_surface.by_matview to public;
            do $$ begin
              execute pg_catalog.format('grant create on database %I to public',
                                        pg_catalog.current_database());
            end $$;
            """
        )
        results = {r.name: r for r in await tool.run_checks(worker)}
    finally:
        await admin.execute(
            """
            drop schema if exists it_worker_surface cascade;
            do $$ begin
              execute pg_catalog.format('revoke create on database %I from public',
                                        pg_catalog.current_database());
            end $$;
            """
        )
        await admin.close()

    assert {name: r.detail for name, r in results.items() if r.status == "FAIL"} == {
        "USAGE on schemas: exactly private, public": "it_worker_surface, private, public",
        "EXECUTE in every usable schema: exactly private.claim_job (not called)": (
            "it_worker_surface.f(integer,text), private.claim_job(text,integer)"
        ),
        "no privilege on other tables or views": (
            "it_worker_surface.by_column, it_worker_surface.by_matview,"
            " it_worker_surface.by_table, it_worker_surface.by_view"
        ),
        "no CREATE on the database or any schema": "it_worker_surface, the database",
    }


async def test_a_session_with_its_own_temp_schema_still_passes_the_surface_checks() -> None:
    """A pooled backend may already hold a temp schema; it is the session's own, not a grant."""
    target = tool.parse_target(require_env("INTEGRATION_WORKER_DATABASE_URL"), role="po_worker")

    async def connect_with_temp_schema(url: str, ssl_context: ssl.SSLContext | None) -> Any:
        conn = await asyncpg.connect(url, ssl=ssl_context if ssl_context is not None else False)
        await conn.execute("create temp table it_own_temp (a integer)")
        return conn

    results = {r.name: r for r in await tool.run_checks(target, connect=connect_with_temp_schema)}

    surface = {name: r.status for name, r in results.items() if name in SURFACE_CHECKS}
    assert surface == dict.fromkeys(SURFACE_CHECKS, "PASS")
