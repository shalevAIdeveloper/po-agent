"""M1-EXTRA-COMMIT on the real po_worker login (PR 14 plan D1, T2; PR 12 `sec` follow-up).

A hook that writes and then tries to end the fenced transaction must leave no row behind,
and the run ends as designed: job, document and extraction `failed` / `internal_error`
(final, never re-run, so never paid twice). Controls show the test isn't vacuous: a
well-behaved hook's writes persist, and a SQL COMMIT on the bare connection really does
commit through a savepoint (why the HookSession, not the savepoint, is the fix).

Needs `supabase start` and the env vars of the ci.yml `db` job (see
test_queue_integration.py). Runs before any production hook exists.
"""

import io
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text

from app.logging import configure_logging
from app.worker import queue
from app.worker.hook import HookSession, HookSessionClosedError, hook_statement
from app.worker.queue import Claim, FencedError
from tests.worker.test_queue_integration import LEASE, World, _rng
from tests.worker.test_queue_integration import world as world

pytestmark = pytest.mark.integration

# Test-only hook statements: the two writes every variant makes before it tries to commit.
_DOC_PAGES = hook_statement(
    "update public.documents d set page_count = 7, updated_at = pg_catalog.now()"
    " where d.org_id = :org and d.id = :doc"
)
_EXTRACTION_WARNINGS = hook_statement(
    "update public.extractions e set warnings = '[]'::jsonb, updated_at = pg_catalog.now()"
    " where e.org_id = :org and e.job_id = :job"
)
_BAD_PAGES = hook_statement(
    "update public.documents d set page_count = 0 where d.org_id = :org and d.id = :doc"
)
_INSERT_EXTRACTION = text(
    "insert into public.extractions (org_id, document_id, job_id, status, parse_path)"
    " values (:org, :doc, :job, 'running', :path)"
)

COMMIT_TEXTS = [
    "COMMIT",
    " commit",
    "CoMmIt",
    "END",
    "ROLLBACK",
    "COMMIT AND CHAIN",
    "RELEASE SAVEPOINT sa_savepoint_1",
    "ROLLBACK TO SAVEPOINT sa_savepoint_1",
    "PREPARE TRANSACTION 'x'",
    "/* x */ commit",
    "select 1; commit",
    "update public.documents set page_count = 7; commit",
    "select pg_catalog.set_config('po.worker_org_id', '', false)",
]

Hook = Callable[[HookSession], Awaitable[None]]


async def _writes(session: HookSession, claim: Claim) -> None:
    ids = {"org": claim.org_id, "doc": claim.document_id, "job": claim.job_id}
    assert (await session.execute(_DOC_PAGES, ids)).rowcount == 1
    assert (await session.execute(_EXTRACTION_WARNINGS, ids)).rowcount == 1


async def _running(world: World) -> Claim:
    """A claimed job, its document `extracting` and a `running` extraction (po_worker)."""
    org = await world.org()
    await world.job(org)
    claim = await queue.claim(world.worker, "it-hook", LEASE)
    assert claim is not None and claim.org_id in world.orgs, "claimed a job of another test"
    await queue.start(world.worker, claim)
    async with queue.fenced(world.worker, claim) as (conn, _job):
        await conn.execute(
            _INSERT_EXTRACTION,
            {
                "org": claim.org_id,
                "doc": claim.document_id,
                "job": claim.job_id,
                "path": f"{claim.org_id}/{claim.document_id}/parse.v1.json",
            },
        )
    return claim


async def _state(world: World, claim: Claim) -> dict[str, Any]:
    async with world.admin.connect() as conn:
        doc = (
            await conn.execute(
                text("select status, error_code, page_count from public.documents where id = :id"),
                {"id": claim.document_id},
            )
        ).one()
        extraction = (
            await conn.execute(
                text(
                    "select status, error_code, warnings, finished_at is not null as finished"
                    " from public.extractions where job_id = :job"
                ),
                {"job": claim.job_id},
            )
        ).one()
    job = await world.job_row(claim.job_id)
    return {
        "job": (job.status, job.last_error),
        "doc": (doc.status, doc.error_code),
        "page_count": doc.page_count,
        "extraction": (extraction.status, extraction.error_code, extraction.finished),
        "warnings": extraction.warnings,
    }


def _variants() -> list[tuple[str, Callable[[Claim], Hook]]]:
    def tries(end: Callable[[HookSession], Awaitable[object]]) -> Callable[[Claim], Hook]:
        def make(claim: Claim) -> Hook:
            async def hook(session: HookSession) -> None:
                await _writes(session, claim)
                await end(session)

            return hook

        return make

    async def call_commit(session: HookSession) -> None:
        await session.commit()  # type: ignore[attr-defined]

    async def text_commit(session: HookSession) -> None:
        await session.execute(text("COMMIT"))  # type: ignore[arg-type]

    async def str_end(session: HookSession) -> None:
        await session.execute("END")  # type: ignore[arg-type]

    variants = [
        ("session.commit()", tries(call_commit)),
        ("execute(text('COMMIT'))", tries(text_commit)),
        ("execute('END')", tries(str_end)),
    ]
    for sql in COMMIT_TEXTS:

        async def built(session: HookSession, sql: str = sql) -> None:
            await session.execute(hook_statement(sql))

        variants.append((f"hook_statement({sql!r})", tries(built)))
    return variants


VARIANTS = _variants()


@pytest.mark.parametrize("ending", ["succeed", "finish"])
@pytest.mark.parametrize("make_hook", [v[1] for v in VARIANTS], ids=[v[0] for v in VARIANTS])
async def test_a_hook_that_writes_then_tries_to_commit_leaves_no_row(
    world: World, make_hook: Callable[[Claim], Hook], ending: str
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    claim = await _running(world)

    if ending == "succeed":
        await queue.succeed(world.worker, claim, extra=make_hook(claim))
    else:
        await queue.finish_with_code(
            world.worker, claim, "schema_validation_failed", rng=_rng(), extra=make_hook(claim)
        )

    state = await _state(world, claim)
    # No row written: both of the hook's writes are gone.
    assert state["page_count"] is None
    assert state["warnings"] is None
    # The run ended as designed, in the same fenced transaction.
    assert state["job"] == ("failed", "internal_error")
    assert state["doc"] == ("failed", "internal_error")
    assert state["extraction"] == ("failed", "internal_error", True)
    # And it no longer owns the job.
    with pytest.raises(FencedError):
        async with queue.fenced(world.worker, claim):
            pass
    events = [json.loads(line)["event"] for line in stream.getvalue().splitlines()]
    assert "worker.extra_failed" in events
    assert "worker.extra_ended_transaction" not in events


async def test_control_a_well_behaved_hook_persists_and_the_job_succeeds(world: World) -> None:
    claim = await _running(world)

    async def hook(session: HookSession) -> None:
        await _writes(session, claim)

    await queue.succeed(world.worker, claim, extra=hook)

    state = await _state(world, claim)
    assert (state["page_count"], state["warnings"]) == (7, [])
    assert state["job"] == ("succeeded", None)
    assert state["extraction"][0] == "running"  # the queue doesn't touch it on success


async def test_a_kept_session_is_dead_after_the_hook(world: World) -> None:
    claim = await _running(world)
    kept: list[HookSession] = []

    async def hook(session: HookSession) -> None:
        kept.append(session)

    await queue.succeed(world.worker, claim, extra=hook)

    with pytest.raises(HookSessionClosedError):
        await kept[0].execute(_DOC_PAGES, {"org": claim.org_id, "doc": claim.document_id})
    assert (await _state(world, claim))["page_count"] is None


async def test_a_real_db_error_in_the_hook_rolls_back_to_the_savepoint(world: World) -> None:
    claim = await _running(world)

    async def hook(session: HookSession) -> None:
        await _writes(session, claim)
        await session.execute(_BAD_PAGES, {"org": claim.org_id, "doc": claim.document_id})

    await queue.succeed(world.worker, claim, extra=hook)

    state = await _state(world, claim)
    assert (state["page_count"], state["warnings"]) == (None, None)
    assert state["job"] == ("failed", "internal_error")
    assert state["extraction"] == ("failed", "internal_error", True)


async def test_hazard_a_sql_commit_inside_a_savepoint_commits_the_outer_write(
    world: World,
) -> None:
    # Why the savepoint alone is not the fix (probe P2): on the bare connection a SQL
    # COMMIT ends the outer transaction, and SQLAlchemy still says it is in one.
    claim = await _running(world)
    ids = {"org": claim.org_id, "doc": claim.document_id}
    with pytest.raises(RuntimeError):
        async with queue.fenced(world.worker, claim) as (conn, _job):
            await conn.execute(_DOC_PAGES._clause, ids)
            await conn.begin_nested()
            await conn.execute(text("commit"))
            assert conn.in_transaction()  # PR 12's backstop alone would miss it
            raise RuntimeError("roll back")

    assert (await _state(world, claim))["page_count"] == 7  # survived the rollback


async def test_backstop_a_hook_reaching_past_its_session_is_fenced(world: World) -> None:
    # Detection only: a hook that digs the connection out of its session and commits is a
    # bug the review must catch; the queue at least stops the run (the lease decides).
    stream = io.StringIO()
    configure_logging(stream=stream)
    claim = await _running(world)

    async def hook(session: HookSession) -> None:
        conn = session._HookSession__conn  # type: ignore[attr-defined]
        await conn.execute(text("commit"))

    with pytest.raises(FencedError):
        await queue.succeed(world.worker, claim, extra=hook)

    state = await _state(world, claim)
    assert state["job"] == ("running", None)  # no outcome written; the lease brings it back
    assert state["extraction"] == ("running", None, False)
    assert "worker.extra_ended_transaction" in stream.getvalue()


@pytest.mark.parametrize(
    "how",
    [
        "select pg_catalog.set_config('po.worker_org_id', :other, false)",
        "select pg_catalog.set_config('po.worker_org_id', :other, true)",
    ],
    # (`update pg_catalog.pg_settings` was probed too: UPDATE 0 for po_worker, nothing
    # changes or persists; the factory refuses it regardless.)
    ids=["session", "local"],
)
async def test_backstop_a_hook_that_switches_its_org_scope_is_fenced(
    world: World, how: str
) -> None:
    # `sec` PR 14 M-1: a session-level change of the org scope keeps the xid, so the
    # backstop also compares the scope. The factory refuses both statements; this hook
    # reaches past its session to prove the runtime check on its own.
    stream = io.StringIO()
    configure_logging(stream=stream)
    claim = await _running(world)
    other = str(await world.org())

    async def hook(session: HookSession) -> None:
        await _writes(session, claim)
        conn = session._HookSession__conn  # type: ignore[attr-defined]
        await conn.execute(text(how), {"other": other})

    with pytest.raises(FencedError):
        await queue.succeed(world.worker, claim, extra=hook)

    state = await _state(world, claim)
    assert (state["page_count"], state["warnings"]) == (None, None)  # rolled back
    assert state["job"] == ("running", None)
    assert "worker.extra_ended_transaction" in stream.getvalue()
    # The setting died with the transaction: no pooled connection carries the other org.
    for _ in range(3):
        async with world.worker.connect() as conn:
            scope = (
                await conn.execute(
                    text("select pg_catalog.current_setting('po.worker_org_id', true)")
                )
            ).scalar_one()
            assert scope in (None, "")
