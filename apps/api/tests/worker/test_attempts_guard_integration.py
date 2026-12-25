"""M1-ATTEMPTS on a real po_worker login (PR 12 plan D2, the half pgTAP can't carry).

pgTAP acts as po_worker through SET ROLE, so its session_user is postgres. Here the session
itself is po_worker: outside claim_job, session_user = current_user = po_worker; inside it
(SECURITY DEFINER, owner postgres) current_user is postgres. So a guard on session_user
would refuse claim_job's own attempts + 1 below, and a guard on current_user lets it through
while refusing the worker's direct + 1.

Needs `supabase start` and the env vars of the ci.yml `db` job.
"""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.db import sqlstate, to_async_url
from app.worker import queue
from app.worker.db import scoped_to_org
from tests.integration_support import require_env

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class World:
    admin: AsyncEngine
    worker: AsyncEngine
    org: UUID
    job: UUID


@pytest.fixture
async def world() -> AsyncIterator[World]:
    admin = create_async_engine(to_async_url(require_env("INTEGRATION_DATABASE_URL")))
    worker = create_async_engine(to_async_url(require_env("INTEGRATION_WORKER_DATABASE_URL")))
    org, doc, job = uuid4(), uuid4(), uuid4()
    try:
        async with admin.begin() as conn:
            live = (
                await conn.execute(
                    text("select count(*) from public.jobs where status in ('queued', 'running')")
                )
            ).scalar_one()
            assert live == 0, "a live job left by another test (Q-PR12-6)"
            await conn.execute(
                text(
                    "insert into public.organizations (id, name, slug)"
                    " values (:id, 'Attempts guard', :slug)"
                ),
                {"id": org, "slug": f"it-attempts-{org.hex[:12]}"},
            )
            await conn.execute(
                text(
                    "insert into public.documents"
                    " (id, org_id, storage_path, mime, sha256, size_bytes, original_filename)"
                    " values (:id, :org, :path, 'application/pdf', :sha, 100, 'po.pdf')"
                ),
                {"id": doc, "org": org, "path": f"{org}/{doc}/original", "sha": doc.hex * 2},
            )
            await conn.execute(
                text("update public.documents set status = 'received' where id = :id"), {"id": doc}
            )
            await conn.execute(
                text("insert into public.jobs (id, org_id, document_id) values (:id, :org, :doc)"),
                {"id": job, "org": org, "doc": doc},
            )
        yield World(admin, worker, org, job)
    finally:
        async with admin.begin() as conn:
            await conn.execute(text("delete from public.organizations where id = :id"), {"id": org})
        await admin.dispose()
        await worker.dispose()


async def _attempts(world: World) -> tuple[int, int]:
    async with world.admin.connect() as conn:
        row = (
            await conn.execute(
                text("select attempts, requeues from public.jobs where id = :id"),
                {"id": world.job},
            )
        ).one()
    return row.attempts, row.requeues


async def _as_worker(world: World, statement: str) -> str | None:
    """Runs one UPDATE as the real po_worker, scoped to the org; its SQLSTATE or None."""
    try:
        async with world.worker.begin() as conn:
            await scoped_to_org(conn, world.org)
            await conn.execute(text(statement), {"id": world.job})
    except DBAPIError as error:
        return sqlstate(error)
    return None


async def test_the_session_is_po_worker_and_claim_job_still_counts(world: World) -> None:
    async with world.worker.connect() as conn:
        users = (await conn.execute(text("select session_user::text, current_user::text"))).one()
    assert tuple(users) == ("po_worker", "po_worker")

    claimed = await queue.claim(world.worker, "it-guard", 1500)

    assert claimed is not None and claimed.job_id == world.job
    assert await _attempts(world) == (1, 0)


async def test_a_direct_attempts_change_is_refused_and_a_requeue_passes(world: World) -> None:
    assert await queue.claim(world.worker, "it-guard", 1500) is not None

    plus_one = "update public.jobs set attempts = attempts + 1 where id = :id"
    double_count = (
        "update public.jobs set status = 'queued', attempts = attempts - 1,"
        " requeues = requeues + 2 where id = :id"
    )
    requeue = (
        "update public.jobs set status = 'queued', attempts = attempts - 1,"
        " requeues = requeues + 1 where id = :id"
    )

    assert await _as_worker(world, plus_one) == "42501"
    assert await _as_worker(world, double_count) == "42501"
    assert await _attempts(world) == (1, 0)
    assert await _as_worker(world, requeue) is None
    assert await _attempts(world) == (0, 1)
