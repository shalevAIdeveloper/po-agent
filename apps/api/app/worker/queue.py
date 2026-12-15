"""The job queue on private.claim_job (ADR 0013 "Job queue", plan D3, D1a).

- `claim()` runs claim_job in its own short READ COMMITTED transaction, so the claim is
  committed before any work and no transaction stays open during I/O (ADR 0003).
- Every later write goes through `fenced()`: it scopes the transaction to the job's org,
  then locks the job row only if it is still this run's (`locked_by`, `lock_token`,
  `running`). Every job UPDATE repeats that predicate and must change exactly one row.
  Anything else raises `Fenced`: the transaction rolls back and the run stops writing.
- The outcome writers end a run as ADR 0013's classes say. Times come from the DB clock;
  Python computes only the backoff's seeded delay.
- Lock order: jobs (the fence) -> documents -> extractions, as in claim_job.
- The extra hook (PR 14) gets a `HookSession`, never the connection (M1-EXTRA-COMMIT), and
  runs in a savepoint: a failing hook rolls back alone and the run ends `internal_error`
  in the same fenced transaction. Any run that doesn't succeed fails its `running`
  extraction with its code (ADR 0014, Q-PR14-5).

All SQL is fixed text with bound values (schema-qualified, `test_sql_schema_qualified`).
"""

import random
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Final
from uuid import UUID

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from sqlalchemy.sql.elements import TextClause

from app.worker.db import scoped_to_org
from app.worker.errors import (
    CODE_PATTERN,
    INTERNAL_ERROR,
    REQUEUE_LIMIT_REACHED,
    SPEND_LIMIT_REACHED,
    ErrorClass,
    classify,
)
from app.worker.hook import HookSession

log = structlog.get_logger(__name__)

# jobs_requeues_range in the migration (a test reads the check and compares).
MAX_REQUEUES: Final = 20
BACKOFF_BASE_SECONDS: Final = 30.0
BACKOFF_FACTOR: Final = 4.0
BACKOFF_JITTER: Final = (0.8, 1.2)

# The extra hook (PR 14): the extraction row, written in the same fenced transaction, after
# the fence and before the job update, through a HookSession (no commit, no rollback, data
# statements only). It must do no other I/O (po_worker's 15 s idle-in-transaction limit).
Extra = Callable[[HookSession], Awaitable[None]]


class FencedError(Exception):
    """This run no longer owns its job (reclaimed, requeued or finished): stop writing."""


@dataclass(frozen=True)
class Claim:
    job_id: UUID
    org_id: UUID
    document_id: UUID
    type: str
    lock_token: UUID
    worker_id: str


@dataclass(frozen=True)
class JobState:
    """The job as this run's fence saw it, row-locked until the transaction ends."""

    attempts: int
    max_attempts: int
    requeues: int


def backoff_seconds(attempts: int, rng: random.Random) -> float:
    """30 s x 4^(attempts - 1) x U(0.8, 1.2): ~30 s after attempt 1, ~120 s after 2."""
    low, high = BACKOFF_JITTER
    return BACKOFF_BASE_SECONDS * BACKOFF_FACTOR ** (attempts - 1) * rng.uniform(low, high)


_CLAIM = text(
    "select c.job_id, c.org_id, c.document_id, c.type, c.lock_token"
    " from private.claim_job(:worker, :lease) c"
)

# The fence: the row is locked for the rest of the transaction, so a reclaim waits for it.
_FENCE = text(
    "select j.attempts, j.max_attempts, j.requeues from public.jobs j"
    " where j.id = :job and j.org_id = :org and j.locked_by = :me"
    " and j.lock_token = :token and j.status = 'running'"
    " for update"
)

_JOB_SUCCEEDED = text(
    "update public.jobs j set status = 'succeeded', last_error = null,"
    " updated_at = pg_catalog.now()"
    " where j.id = :job and j.org_id = :org and j.locked_by = :me"
    " and j.lock_token = :token and j.status = 'running'"
)
_JOB_FAILED = text(
    "update public.jobs j set status = 'failed', last_error = :code,"
    " updated_at = pg_catalog.now()"
    " where j.id = :job and j.org_id = :org and j.locked_by = :me"
    " and j.lock_token = :token and j.status = 'running'"
)
_JOB_REQUEUE_TRANSIENT = text(
    "update public.jobs j set status = 'queued', last_error = :code,"
    " run_after = pg_catalog.now() + pg_catalog.make_interval(secs => :delay),"
    " updated_at = pg_catalog.now()"
    " where j.id = :job and j.org_id = :org and j.locked_by = :me"
    " and j.lock_token = :token and j.status = 'running'"
)
# Configuration and deferred give the attempt back and count the requeue (the guard allows
# exactly this change, M1-ATTEMPTS).
_JOB_REQUEUE_CONFIGURATION = text(
    "update public.jobs j set status = 'queued', last_error = :code,"
    " attempts = j.attempts - 1, requeues = j.requeues + 1,"
    " run_after = pg_catalog.now() + interval '15 minutes',"
    " updated_at = pg_catalog.now()"
    " where j.id = :job and j.org_id = :org and j.locked_by = :me"
    " and j.lock_token = :token and j.status = 'running'"
)
_JOB_REQUEUE_DEFERRED = text(
    "update public.jobs j set status = 'queued', last_error = :code,"
    " attempts = j.attempts - 1, requeues = j.requeues + 1,"
    " run_after = (pg_catalog.date_trunc('day', pg_catalog.now() at time zone 'UTC')"
    " + interval '1 day') at time zone 'UTC',"
    " updated_at = pg_catalog.now()"
    " where j.id = :job and j.org_id = :org and j.locked_by = :me"
    " and j.lock_token = :token and j.status = 'running'"
)

_DOC_START = text(
    "update public.documents d set status = 'extracting', error_code = null,"
    " updated_at = pg_catalog.now()"
    " where d.org_id = :org and d.id = :doc and d.status in ('received', 'extracting')"
)
_DOC_FAILED = text(
    "update public.documents d set status = 'failed', error_code = :code,"
    " updated_at = pg_catalog.now()"
    " where d.org_id = :org and d.id = :doc and d.status in ('received', 'extracting')"
)
# Q-PR14-5: every run that doesn't succeed fails its own running extraction (0 or 1 row).
_EXTRACTION_FAILED = text(
    "update public.extractions e set status = 'failed', error_code = :code,"
    " finished_at = pg_catalog.now(), updated_at = pg_catalog.now()"
    " where e.org_id = :org and e.job_id = :job and e.status = 'running'"
)
# The backstop around the hook: the same transaction before and after it (probe P2 e).
# The transaction and the session as a hook must leave them (M1-EXTRA-COMMIT backstop;
# `sec` PR 14 M-1): the xid, the org scope and "no SET ROLE". Any change under the hook,
# however it got past the factory, stops the run; the rollback undoes the setting.
_XID = text(
    "select pg_catalog.pg_current_xact_id()::text"
    " || '/' || coalesce(pg_catalog.current_setting('po.worker_org_id', true), '')"
    " || '/' || (current_user = session_user)::text"
)

_DOC_DEFERRED = text(
    "update public.documents d set status = 'extracting', error_code = :code,"
    " updated_at = pg_catalog.now()"
    " where d.org_id = :org and d.id = :doc and d.status in ('received', 'extracting')"
)


class DocumentStateError(Exception):
    """The document is not in a state this run can start from (no longer received or
    extracting): the run ends `internal_error`."""


def _ids(claim: Claim) -> dict[str, object]:
    return {
        "job": claim.job_id,
        "org": claim.org_id,
        "me": claim.worker_id,
        "token": claim.lock_token,
    }


async def claim(engine: AsyncEngine, worker_id: str, lease_seconds: int) -> Claim | None:
    """Claims one due job (or reclaims an expired lease), committed at once; None if idle."""
    async with engine.connect() as conn:
        conn = await conn.execution_options(isolation_level="READ COMMITTED")
        async with conn.begin():
            row = (
                await conn.execute(_CLAIM, {"worker": worker_id, "lease": lease_seconds})
            ).first()
    if row is None:
        return None
    return Claim(
        job_id=row.job_id,
        org_id=row.org_id,
        document_id=row.document_id,
        type=row.type,
        lock_token=row.lock_token,
        worker_id=worker_id,
    )


@asynccontextmanager
async def fenced(
    engine: AsyncEngine, claim: Claim
) -> AsyncIterator[tuple[AsyncConnection, JobState]]:
    """One transaction that owns the job row, or `FencedError` and a rollback."""
    async with engine.begin() as conn:
        await scoped_to_org(conn, claim.org_id)
        row = (await conn.execute(_FENCE, _ids(claim))).first()
        if row is None:
            log.warning("worker.fenced", job_id=str(claim.job_id))
            raise FencedError
        yield (
            conn,
            JobState(attempts=row.attempts, max_attempts=row.max_attempts, requeues=row.requeues),
        )


async def owns(conn: AsyncConnection, claim: Claim) -> bool:
    """In a transaction already scoped to the org: whether this run still owns its job,
    row-locking it if so (the fence read, not raising). For a write that must happen
    either way, such as an already-billed call's llm_calls row (ADR 0013, plan D4)."""
    return (await conn.execute(_FENCE, _ids(claim))).first() is not None


async def _update_job(
    conn: AsyncConnection, claim: Claim, statement: TextClause, **values: object
) -> None:
    result = await conn.execute(statement, {**_ids(claim), **values})
    if result.rowcount != 1:
        log.warning("worker.fenced", job_id=str(claim.job_id))
        raise FencedError


def _check_code(code: str) -> str:
    if not CODE_PATTERN.fullmatch(code):
        raise ValueError("outcome codes are lower-case words")
    return code


async def start(engine: AsyncEngine, claim: Claim) -> None:
    """The run begins: the document is `extracting`, a deferred run's code cleared."""
    async with fenced(engine, claim) as (conn, _state):
        result = await conn.execute(_DOC_START, {"org": claim.org_id, "doc": claim.document_id})
        if result.rowcount != 1:
            raise DocumentStateError


async def _current_xid(conn: AsyncConnection) -> str:
    return str((await conn.execute(_XID)).scalar_one())


async def _run_extra(conn: AsyncConnection, claim: Claim, extra: Extra | None) -> bool:
    """Runs the hook in a savepoint, through a HookSession. False when it failed: its
    writes are rolled back and the caller ends the run `internal_error` in this same
    transaction (`sec` PR 12 M-2, plan D1). `FencedError` when the transaction it started
    in is gone (M1-EXTRA-COMMIT backstop: detected, never expected)."""
    if extra is None:
        return True
    xid = await _current_xid(conn)
    savepoint = await conn.begin_nested()
    session = HookSession(conn)
    failed: str | None = None
    try:
        await extra(session)
    except FencedError:
        raise
    except Exception as error:
        # Every other failure, a DB error included: a re-run after the lease could pay
        # again, so the run ends final.
        failed = type(error).__name__
    finally:
        session._close()
    if failed is not None:
        log.error("worker.extra_failed", job_id=str(claim.job_id), error=failed)
        await savepoint.rollback()
    if (
        not conn.in_transaction()
        or (failed is None and not savepoint.is_active)
        or await _current_xid(conn) != xid
    ):
        # The transaction ended under the hook: the row lock and the org scope are gone,
        # so this run can no longer prove it owns the job. Stop; the lease decides.
        log.error("worker.extra_ended_transaction", job_id=str(claim.job_id))
        raise FencedError
    if failed is not None:
        return False
    await savepoint.commit()
    return True


async def _fail_extraction(conn: AsyncConnection, claim: Claim, code: str) -> None:
    await conn.execute(_EXTRACTION_FAILED, {"org": claim.org_id, "job": claim.job_id, "code": code})


async def succeed(engine: AsyncEngine, claim: Claim, *, extra: Extra | None = None) -> None:
    """The job is done. PR 14's `extra` writes the extraction and the document's result."""
    async with fenced(engine, claim) as (conn, _state):
        if await _run_extra(conn, claim, extra):
            await _update_job(conn, claim, _JOB_SUCCEEDED)
        else:
            await _fail(conn, claim, INTERNAL_ERROR)


async def _fail(conn: AsyncConnection, claim: Claim, code: str) -> None:
    await _update_job(conn, claim, _JOB_FAILED, code=code)
    await conn.execute(_DOC_FAILED, {"org": claim.org_id, "doc": claim.document_id, "code": code})
    await _fail_extraction(conn, claim, code)


async def finish_with_code(
    engine: AsyncEngine,
    claim: Claim,
    code: str,
    *,
    rng: random.Random,
    extra: Extra | None = None,
) -> ErrorClass:
    """Ends the run by its code's class (ADR 0013); returns the class actually applied."""
    _check_code(code)
    error_class = classify(code)
    async with fenced(engine, claim) as (conn, state):
        if not await _run_extra(conn, claim, extra):
            code, error_class = INTERNAL_ERROR, ErrorClass.FINAL
        if error_class is ErrorClass.TRANSIENT and state.attempts >= state.max_attempts:
            # The last attempt: final, with the last transient code (ADR 0013).
            error_class = ErrorClass.FINAL
        if (
            error_class in (ErrorClass.CONFIGURATION, ErrorClass.DEFERRED)
            and state.requeues >= MAX_REQUEUES
        ):
            # The requeue cap (owner, option (a)): a bug can't requeue forever.
            log.error("worker.requeue_limit", job_id=str(claim.job_id), code=code)
            code, error_class = REQUEUE_LIMIT_REACHED, ErrorClass.FINAL

        if error_class is ErrorClass.FINAL:
            await _fail(conn, claim, code)
        elif error_class is ErrorClass.TRANSIENT:
            delay = backoff_seconds(state.attempts, rng)
            await _update_job(conn, claim, _JOB_REQUEUE_TRANSIENT, code=code, delay=delay)
            await _fail_extraction(conn, claim, code)
        elif error_class is ErrorClass.CONFIGURATION:
            log.error("worker.config_error", job_id=str(claim.job_id), code=code)
            await _update_job(conn, claim, _JOB_REQUEUE_CONFIGURATION, code=code)
            await _fail_extraction(conn, claim, code)
        else:
            await _update_job(conn, claim, _JOB_REQUEUE_DEFERRED, code=code)
            await conn.execute(
                _DOC_DEFERRED,
                {"org": claim.org_id, "doc": claim.document_id, "code": SPEND_LIMIT_REACHED},
            )
            await _fail_extraction(conn, claim, code)
    return error_class
