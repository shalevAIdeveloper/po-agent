"""The queue on the real po_worker login (ADR 0013 "Job queue"; PR 12 plan D4, D6, acc. 9).

claim_job is global FIFO, so every test asserts first that no live job exists outside its
own orgs (Q-PR12-6): a leftover from another test fails loudly instead of being claimed.

Needs `supabase start` and the env vars of the ci.yml `db` job:
INTEGRATION_DATABASE_URL (postgres: setup, aging leases, reading rows, cleanup) and
INTEGRATION_WORKER_DATABASE_URL (po_worker: every queue call).
"""

import asyncio
import io
import json
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.db import sqlstate, to_async_url
from app.logging import configure_logging
from app.worker import make_queue_tick, queue
from app.worker.errors import ErrorClass
from app.worker.queue import Claim, FencedError
from app.worker.steps import Outcome
from tests.integration_support import require_env

pytestmark = pytest.mark.integration

LEASE = 1500
LIVE_ELSEWHERE = text(
    "select count(*) from public.jobs j"
    " where j.status in ('queued', 'running') and not (j.org_id = any(:orgs))"
)


def _rng() -> random.Random:
    return random.Random(3)  # noqa: S311 - seeded jitter in a test, not security


@dataclass
class World:
    admin: AsyncEngine
    worker: AsyncEngine
    orgs: list[UUID] = field(default_factory=list)

    async def org(self) -> UUID:
        org = uuid4()
        async with self.admin.begin() as conn:
            await conn.execute(
                text(
                    "insert into public.organizations (id, name, slug)"
                    " values (:id, 'Queue test', :slug)"
                ),
                {"id": org, "slug": f"it-queue-{org.hex[:12]}"},
            )
        self.orgs.append(org)
        return org

    async def job(self, org: UUID) -> tuple[UUID, UUID]:
        """A received document with a queued job, as confirm_upload leaves them."""
        job, doc = uuid4(), uuid4()
        async with self.admin.begin() as conn:
            await conn.execute(
                text(
                    "insert into public.documents"
                    " (id, org_id, storage_path, mime, sha256, size_bytes, original_filename)"
                    " values (:id, :org, :path, 'application/pdf', :sha, 100, 'po.pdf')"
                ),
                {"id": doc, "org": org, "path": f"{org}/{doc}/original", "sha": doc.hex * 2},
            )
            await conn.execute(
                text("update public.documents set status = 'received' where id = :id"),
                {"id": doc},
            )
            await conn.execute(
                text(
                    "insert into public.jobs (id, org_id, document_id, run_after)"
                    " values (:id, :org, :doc, now() - interval '1 minute')"
                ),
                {"id": job, "org": org, "doc": doc},
            )
        return job, doc

    async def sql(self, statement: str, **params: Any) -> None:
        async with self.admin.begin() as conn:
            await conn.execute(text(statement), params)

    async def job_row(self, job: UUID) -> Any:
        async with self.admin.connect() as conn:
            return (
                await conn.execute(
                    text(
                        "select status, attempts, requeues, last_error, lock_token, locked_by,"
                        " run_after from public.jobs where id = :id"
                    ),
                    {"id": job},
                )
            ).one()

    async def doc_row(self, doc: UUID) -> Any:
        async with self.admin.connect() as conn:
            return (
                await conn.execute(
                    text("select status, error_code from public.documents where id = :id"),
                    {"id": doc},
                )
            ).one()

    async def age_lease(self, job: UUID) -> None:
        await self.sql(
            "update public.jobs set locked_at = now() - interval '1501 seconds' where id = :id",
            id=job,
        )

    async def make_due(self, job: UUID) -> None:
        await self.sql("update public.jobs set run_after = now() where id = :id", id=job)


@pytest.fixture
async def world() -> AsyncIterator[World]:
    admin = create_async_engine(to_async_url(require_env("INTEGRATION_DATABASE_URL")))
    worker = create_async_engine(to_async_url(require_env("INTEGRATION_WORKER_DATABASE_URL")))
    world = World(admin, worker)
    try:
        async with admin.connect() as conn:
            leftover = (await conn.execute(LIVE_ELSEWHERE, {"orgs": []})).scalar_one()
        assert leftover == 0, (
            f"{leftover} live job(s) left by another test: claim_job is global FIFO, so the"
            " queue tests would claim them. Fix that test's cleanup (Q-PR12-6)."
        )
        yield world
    finally:
        if world.orgs:
            async with admin.begin() as conn:
                await conn.execute(
                    text("delete from public.organizations where id = any(:ids)"),
                    {"ids": world.orgs},
                )
        await admin.dispose()
        await worker.dispose()


async def _claim(world: World, worker_id: str = "it-worker-a") -> Claim:
    claimed = await queue.claim(world.worker, worker_id, LEASE)
    assert claimed is not None
    assert claimed.org_id in world.orgs, "claimed a job of another test"
    return claimed


# ===== claiming =====
async def test_two_concurrent_claimers_never_get_the_same_job(world: World) -> None:
    org = await world.org()
    jobs = {(await world.job(org))[0] for _ in range(20)}
    second = create_async_engine(to_async_url(require_env("INTEGRATION_WORKER_DATABASE_URL")))

    async def drain(engine: AsyncEngine, worker_id: str) -> list[UUID]:
        got = []
        while (claimed := await queue.claim(engine, worker_id, LEASE)) is not None:
            got.append(claimed.job_id)
        return got

    try:
        a, b = await asyncio.gather(drain(world.worker, "it-a"), drain(second, "it-b"))
    finally:
        await second.dispose()

    assert len(a) + len(b) == 20
    assert set(a) | set(b) == jobs
    assert not set(a) & set(b)


async def test_a_locked_job_is_skipped_never_waited_for(world: World) -> None:
    org = await world.org()
    first, _ = await world.job(org)
    await world.sql(
        "update public.jobs set run_after = now() - interval '1 hour' where id = :id", id=first
    )
    second, _ = await world.job(org)
    # A worker that would wait for a lock fails fast instead (55P03).
    impatient = create_async_engine(
        to_async_url(require_env("INTEGRATION_WORKER_DATABASE_URL")),
        connect_args={"server_settings": {"lock_timeout": "1000"}},
    )
    try:
        async with world.admin.begin() as holder:
            await holder.execute(
                text("select 1 from public.jobs where id = :id for update"), {"id": first}
            )
            claimed = await queue.claim(impatient, "it-impatient", LEASE)
    finally:
        await impatient.dispose()

    assert claimed is not None
    assert claimed.job_id == second


async def test_an_expired_lease_is_reclaimed_with_a_new_token(world: World) -> None:
    org = await world.org()
    job, _ = await world.job(org)
    a = await _claim(world, "it-a")
    await world.age_lease(job)

    b = await _claim(world, "it-b")

    assert b.job_id == job
    assert b.lock_token != a.lock_token
    row = await world.job_row(job)
    assert (row.status, row.attempts, row.locked_by) == ("running", 2, "it-b")


async def test_an_exhausted_expired_job_is_swept_to_lease_expired(world: World) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    await world.sql(
        "update public.jobs set status = 'running' where id = :id;",
        id=job,
    )
    await world.sql(
        "update public.jobs set attempts = 3, locked_at = now() - interval '1501 seconds',"
        " locked_by = 'gone', lock_token = gen_random_uuid() where id = :id",
        id=job,
    )

    assert await queue.claim(world.worker, "it-sweeper", LEASE) is None

    assert (await world.job_row(job)).last_error == "lease_expired"
    assert (await world.job_row(job)).status == "failed"
    assert tuple(await world.doc_row(doc)) == ("failed", "lease_expired")


# ===== outcomes =====
async def test_max_attempts_transient_failures_end_failed_with_the_last_code(world: World) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    applied = []
    for _ in range(3):
        claimed = await _claim(world)
        await queue.start(world.worker, claimed)
        applied.append(
            await queue.finish_with_code(world.worker, claimed, "llm_unavailable", rng=_rng())
        )
        await world.make_due(job)

    assert applied == [ErrorClass.TRANSIENT, ErrorClass.TRANSIENT, ErrorClass.FINAL]
    row = await world.job_row(job)
    assert (row.status, row.attempts, row.last_error) == ("failed", 3, "llm_unavailable")
    assert tuple(await world.doc_row(doc)) == ("failed", "llm_unavailable")
    assert await queue.claim(world.worker, "it-a", LEASE) is None


async def test_the_transient_backoff_uses_the_db_clock(world: World) -> None:
    org = await world.org()
    job, _ = await world.job(org)
    claimed = await _claim(world)

    await queue.finish_with_code(world.worker, claimed, "llm_rate_limited", rng=_rng())

    async with world.admin.connect() as conn:
        seconds = (
            await conn.execute(
                text(
                    "select extract(epoch from run_after - now()) from public.jobs where id = :id"
                ),
                {"id": job},
            )
        ).scalar_one()
    expected = queue.backoff_seconds(1, _rng())
    assert expected - 5 < float(seconds) <= expected


async def test_five_configuration_requeues_keep_attempts_at_0(world: World) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    for _ in range(5):
        claimed = await _claim(world)
        await queue.start(world.worker, claimed)
        assert (
            await queue.finish_with_code(world.worker, claimed, "llm_auth", rng=_rng())
            is ErrorClass.CONFIGURATION
        )
        await world.make_due(job)

    row = await world.job_row(job)
    assert (row.status, row.attempts, row.requeues, row.last_error) == ("queued", 0, 5, "llm_auth")
    assert (await world.doc_row(doc)).status == "extracting"


async def test_at_the_requeue_cap_a_configuration_error_is_final(world: World) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    await world.sql("update public.jobs set requeues = 20 where id = :id", id=job)
    claimed = await _claim(world)

    applied = await queue.finish_with_code(world.worker, claimed, "llm_config", rng=_rng())

    assert applied is ErrorClass.FINAL
    row = await world.job_row(job)
    assert (row.status, row.requeues, row.last_error) == ("failed", 20, "requeue_limit_reached")
    assert tuple(await world.doc_row(doc)) == ("failed", "requeue_limit_reached")


async def test_deferred_waits_for_the_next_utc_midnight_and_start_clears_it(world: World) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    claimed = await _claim(world)
    await queue.start(world.worker, claimed)

    applied = await queue.finish_with_code(world.worker, claimed, "spend_limit_reached", rng=_rng())

    assert applied is ErrorClass.DEFERRED
    async with world.admin.connect() as conn:
        on_midnight = (
            await conn.execute(
                text(
                    "select run_after = (date_trunc('day', now() at time zone 'UTC')"
                    " + interval '1 day') at time zone 'UTC' from public.jobs where id = :id"
                ),
                {"id": job},
            )
        ).scalar_one()
    assert on_midnight
    row = await world.job_row(job)
    assert (row.status, row.attempts, row.requeues) == ("queued", 0, 1)
    assert tuple(await world.doc_row(doc)) == ("extracting", "spend_limit_reached")

    await world.make_due(job)
    await queue.start(world.worker, await _claim(world))

    assert tuple(await world.doc_row(doc)) == ("extracting", None)


async def test_success_finishes_the_job(world: World) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    claimed = await _claim(world)
    await queue.start(world.worker, claimed)

    await queue.succeed(world.worker, claimed)

    assert (await world.job_row(job)).status == "succeeded"
    # extracting -> extracted is PR 14's, through `extra` (Q-PR12-3).
    assert (await world.doc_row(doc)).status == "extracting"


async def test_last_error_is_a_code_never_exception_text(world: World) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    canary = "ACME Corp PO 4471 ship to 12 Elm St"
    stream = io.StringIO()
    configure_logging(stream=stream)

    async def step(_engine: AsyncEngine, _claim: Claim) -> Outcome:
        raise RuntimeError(canary)

    tick = make_queue_tick(world.worker, "it-tick", LEASE, {"extract_document": step}, rng=_rng())
    assert await tick() is True

    row = await world.job_row(job)
    assert (row.status, row.last_error) == ("failed", "internal_error")
    assert tuple(await world.doc_row(doc)) == ("failed", "internal_error")
    assert canary not in stream.getvalue()
    assert "Elm" not in json.dumps([str(v) for v in (*row, *await world.doc_row(doc))])


# ===== fencing (plan D4) =====
@pytest.mark.parametrize("c_is_a", [False, True], ids=["c-other-worker", "c-same-worker-id-as-a"])
async def test_a_stale_run_is_fenced_out_at_every_step(world: World, c_is_a: bool) -> None:
    org = await world.org()
    job, doc = await world.job(org)
    a = await _claim(world, "it-a")
    await queue.start(world.worker, a)

    async def a_is_fenced() -> None:
        with pytest.raises(FencedError):
            await queue.succeed(world.worker, a)
        async with world.worker.begin() as conn:
            await _scope(conn, org)
            result = await conn.execute(queue._JOB_SUCCEEDED, queue._ids(a))
            assert result.rowcount == 0

    await world.age_lease(job)
    b = await _claim(world, "it-b")
    await a_is_fenced()

    # B's configuration requeue: attempts back to A's value, yet A still can't write.
    await queue.finish_with_code(world.worker, b, "llm_auth", rng=_rng())
    await a_is_fenced()
    # B after its own requeue: its token is still on the row, only `running` stops it.
    assert (await world.job_row(job)).lock_token == b.lock_token
    with pytest.raises(FencedError):
        await queue.succeed(world.worker, b)

    await world.make_due(job)
    c = await _claim(world, "it-a" if c_is_a else "it-c")
    assert c.worker_id == ("it-a" if c_is_a else "it-c")
    await a_is_fenced()

    row = await world.job_row(job)
    assert (row.status, row.attempts, row.lock_token) == ("running", 2, c.lock_token)
    assert tuple(await world.doc_row(doc)) == ("extracting", None)


async def _scope(conn: AsyncConnection, org: UUID) -> None:
    from app.worker.db import scoped_to_org

    await scoped_to_org(conn, org)


# ===== no deadlock between the sweep/reclaim and fenced writes (CI; skipped locally) =====
async def test_no_deadlock_between_claims_and_fenced_writes(world: World) -> None:
    org = await world.org()
    for _ in range(10):
        await world.job(org)
    other = create_async_engine(to_async_url(require_env("INTEGRATION_WORKER_DATABASE_URL")))
    errors: list[str | None] = []

    async def writer() -> None:
        for _ in range(50):
            claimed = await queue.claim(world.worker, "it-writer", LEASE)
            if claimed is None:
                await world.sql(
                    "update public.jobs set run_after = now()"
                    " where org_id = :org and status = 'queued'",
                    org=org,
                )
                continue
            try:
                await queue.start(world.worker, claimed)
                await queue.finish_with_code(world.worker, claimed, "llm_auth", rng=_rng())
            except FencedError:
                pass
            except Exception as error:
                errors.append(sqlstate(error) or type(error).__name__)

    async def reclaimer() -> None:
        for _ in range(50):
            await world.sql(
                "update public.jobs set locked_at = now() - interval '1501 seconds'"
                " where org_id = :org and status = 'running'",
                org=org,
            )
            try:
                await queue.claim(other, "it-reclaimer", LEASE)
            except Exception as error:
                errors.append(sqlstate(error) or type(error).__name__)

    try:
        await asyncio.wait_for(asyncio.gather(writer(), reclaimer()), timeout=45)
    finally:
        await other.dispose()

    assert "40P01" not in errors
    assert errors == []
