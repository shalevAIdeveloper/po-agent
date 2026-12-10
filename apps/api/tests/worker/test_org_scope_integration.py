"""po.worker_org_id as the real po_worker sees it (ADR 0013 "Org scoping per transaction").

The setting is transaction-local: visible inside the transaction that set it, unset in the
next one on the same connection; unset means po_worker sees nothing. Also proves, on a real
po_worker login, what pgTAP can't (SET ROLE is checked against the session user there):
po_worker can't switch to `authenticated`.

Needs `supabase start` and the env vars of the ci.yml `db` job:
INTEGRATION_DATABASE_URL (postgres, setup/cleanup only), INTEGRATION_WORKER_DATABASE_URL.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.db import sqlstate, to_async_url
from app.worker.db import scoped_to_org
from tests.integration_support import require_env

pytestmark = pytest.mark.integration

COUNT_ALL = text(
    "select (select count(*) from public.documents) + (select count(*) from public.jobs)"
    " + (select count(*) from public.extractions) + (select count(*) from public.llm_calls)"
)
COUNT_DOC = text("select count(*) from public.documents d where d.id = :id")
SETTING = text("select nullif(pg_catalog.current_setting('po.worker_org_id', true), '')")


@dataclass(frozen=True)
class World:
    worker: AsyncEngine
    org: UUID
    document: UUID


@pytest.fixture
async def world() -> AsyncIterator[World]:
    admin = create_async_engine(to_async_url(require_env("INTEGRATION_DATABASE_URL")))
    worker = create_async_engine(to_async_url(require_env("INTEGRATION_WORKER_DATABASE_URL")))
    org, document = uuid4(), uuid4()
    try:
        async with admin.begin() as conn:
            await conn.execute(
                text(
                    "insert into public.organizations (id, name, slug)"
                    " values (:id, 'Worker scope', :slug)"
                ),
                {"id": org, "slug": f"it-worker-{org.hex[:12]}"},
            )
            # As register_document would (postgres; awaiting_upload).
            await conn.execute(
                text(
                    "insert into public.documents"
                    " (id, org_id, storage_path, mime, sha256, size_bytes, original_filename)"
                    " values (:id, :org, :path, 'application/pdf', :sha, 1, 'po.pdf')"
                ),
                {
                    "id": document,
                    "org": org,
                    "path": f"{org}/{document}/original",
                    "sha": org.hex * 2,
                },
            )
        yield World(worker=worker, org=org, document=document)
    finally:
        async with admin.begin() as conn:
            await conn.execute(
                text("delete from public.organizations o where o.id = :id"), {"id": org}
            )
        await worker.dispose()
        await admin.dispose()


async def test_unset_sees_nothing(world: World) -> None:
    async with world.worker.connect() as conn:
        assert await conn.scalar(SETTING) is None
        assert await conn.scalar(COUNT_ALL) == 0
        assert await conn.scalar(COUNT_DOC, {"id": world.document}) == 0


async def test_the_setting_lives_exactly_one_transaction(world: World) -> None:
    async with world.worker.connect() as conn:
        async with conn.begin():
            await scoped_to_org(conn, world.org)
            assert await conn.scalar(SETTING) == str(world.org)
            assert await conn.scalar(COUNT_DOC, {"id": world.document}) == 1
        # Committed: a new transaction on the same connection sees it unset again.
        async with conn.begin():
            assert await conn.scalar(SETTING) is None
            assert await conn.scalar(COUNT_DOC, {"id": world.document}) == 0


async def test_another_org_sees_nothing_of_it(world: World) -> None:
    async with world.worker.connect() as conn, conn.begin():
        await scoped_to_org(conn, uuid4())
        assert await conn.scalar(COUNT_DOC, {"id": world.document}) == 0


async def test_po_worker_cannot_switch_to_authenticated(world: World) -> None:
    async with world.worker.connect() as conn:
        with pytest.raises(DBAPIError) as raised:
            await conn.execute(text("set role authenticated"))
        assert sqlstate(raised.value) == "42501"


async def test_po_worker_has_its_role_timeouts(world: World) -> None:
    async with world.worker.connect() as conn:
        assert await conn.scalar(text("show statement_timeout")) == "8s"
        assert await conn.scalar(text("show idle_in_transaction_session_timeout")) == "15s"
