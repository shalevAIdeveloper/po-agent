"""The queue's fencing, outcomes and backoff over a fake connection (PR 12 plan D3, D1a).

The SQL itself runs on the real po_worker in test_queue_integration.py; here: which
statements run, in which order, with which values, and what a 0-row write means.
"""

import io
import json
import random
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.sql.elements import TextClause

from app.logging import configure_logging
from app.worker import make_queue_tick, queue
from app.worker.db import _SET_ORG
from app.worker.errors import ErrorClass, JobError, UnknownErrorCodeError
from app.worker.hook import HookSession, HookSessionClosedError, hook_statement
from app.worker.queue import Claim, FencedError
from app.worker.steps import Outcome

MIGRATIONS = Path(__file__).resolve().parents[4] / "supabase" / "migrations"
JOB_UPDATES = {
    name: value
    for name, value in vars(queue).items()
    if name.startswith("_JOB_") and isinstance(value, TextClause)
}


@dataclass
class Row:
    attempts: int = 1
    max_attempts: int = 3
    requeues: int = 0


@dataclass
class Result:
    rowcount: int = 1
    row: Any = None
    scalar: Any = None
    returns_rows: bool = False

    def first(self) -> Any:
        return self.row

    def scalar_one(self) -> Any:
        return self.scalar

    def all(self) -> list[Any]:
        return []


@dataclass
class FakeSavepoint:
    conn: "FakeConn"
    is_active: bool = True

    async def rollback(self) -> None:
        self.conn.log.append(("rollback_to", {}))
        self.is_active = False

    async def commit(self) -> None:
        self.conn.log.append(("release", {}))
        self.is_active = False


@dataclass
class FakeConn:
    fence: Row | None = field(default_factory=Row)
    job_rowcount: int = 1
    doc_rowcount: int = 1
    log: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    open: bool = True
    xids: list[str] = field(default_factory=lambda: ["100"])
    savepoints: list[FakeSavepoint] = field(default_factory=list)

    def in_transaction(self) -> bool:
        return self.open

    async def begin_nested(self) -> FakeSavepoint:
        self.log.append(("savepoint", {}))
        self.savepoints.append(FakeSavepoint(self))
        return self.savepoints[-1]

    async def execute(self, statement: TextClause, params: dict[str, Any] | None = None) -> Result:
        name = _name(statement)
        self.log.append((name, dict(params or {})))
        if statement is queue._FENCE:
            return Result(row=self.fence)
        if statement is queue._XID:
            # The first read is the hook's start; a later one may differ (a test's choice).
            return Result(scalar=self.xids.pop(0) if len(self.xids) > 1 else self.xids[0])
        if name.startswith("_JOB_"):
            return Result(rowcount=self.job_rowcount)
        if name.startswith("_DOC_"):
            return Result(rowcount=self.doc_rowcount)
        return Result()

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.log]


def _name(statement: TextClause) -> str:
    if statement is _SET_ORG:
        return "set_org"
    for name, value in vars(queue).items():
        if value is statement:
            return name
    return "extra"


@dataclass
class FakeEngine:
    conn: FakeConn
    committed: int = 0
    rolled_back: int = 0

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[FakeConn]:
        try:
            yield self.conn
        except BaseException:
            self.rolled_back += 1
            raise
        self.committed += 1


def _seeded(seed: int) -> random.Random:
    return random.Random(seed)  # noqa: S311 - seeded jitter in a test, not security


def _claim() -> Claim:
    return Claim(
        job_id=uuid4(),
        org_id=uuid4(),
        document_id=uuid4(),
        type="extract_document",
        lock_token=uuid4(),
        worker_id="host-1-0a1b2c3d",
    )


def _engine(**conn: Any) -> FakeEngine:
    return FakeEngine(FakeConn(**conn))


async def _finish(engine: FakeEngine, code: str, **kwargs: Any) -> ErrorClass:
    return await queue.finish_with_code(
        engine,  # type: ignore[arg-type]
        _claim(),
        code,
        rng=kwargs.pop("rng", _seeded(1)),
        **kwargs,
    )


# ===== the fence predicate =====
PREDICATE = (
    "j.id = :job and j.org_id = :org and j.locked_by = :me"
    " and j.lock_token = :token and j.status = 'running'"
)


def test_the_fence_locks_the_row_only_if_it_is_still_this_runs() -> None:
    assert PREDICATE in queue._FENCE.text
    assert queue._FENCE.text.endswith(" for update")


def test_every_job_update_repeats_the_fence_predicate() -> None:
    assert set(JOB_UPDATES) == {
        "_JOB_SUCCEEDED",
        "_JOB_FAILED",
        "_JOB_REQUEUE_TRANSIENT",
        "_JOB_REQUEUE_CONFIGURATION",
        "_JOB_REQUEUE_DEFERRED",
    }
    for name, statement in JOB_UPDATES.items():
        assert statement.text.endswith(PREDICATE), name


def test_only_configuration_and_deferred_give_the_attempt_back() -> None:
    give_back = "attempts = j.attempts - 1, requeues = j.requeues + 1"
    assert {n for n, s in JOB_UPDATES.items() if give_back in s.text} == {
        "_JOB_REQUEUE_CONFIGURATION",
        "_JOB_REQUEUE_DEFERRED",
    }
    assert {n for n, s in JOB_UPDATES.items() if "attempts" in s.text} == {
        "_JOB_REQUEUE_CONFIGURATION",
        "_JOB_REQUEUE_DEFERRED",
    }


def test_requeue_times_are_15_minutes_and_the_next_utc_midnight() -> None:
    # The DB clock decides both (ADR 0013); the midnight is UTC whatever the session's
    # TimeZone, so a non-UTC po_worker setting can't move it.
    configuration = queue._JOB_REQUEUE_CONFIGURATION.text
    deferred = queue._JOB_REQUEUE_DEFERRED.text
    assert " run_after = pg_catalog.now() + interval '15 minutes'," in configuration
    assert (
        " run_after = (pg_catalog.date_trunc('day', pg_catalog.now() at time zone 'UTC')"
        " + interval '1 day') at time zone 'UTC',"
    ) in deferred


def test_max_requeues_is_the_migrations_check() -> None:
    sql = (MIGRATIONS / "20261213092651_jobs_attempts_guard.sql").read_text(encoding="utf-8")

    assert re.search(r"check \(requeues between 0 and (\d+)\)", sql).group(1) == str(  # type: ignore[union-attr]
        queue.MAX_REQUEUES
    )


# ===== fenced() =====
async def test_a_fenced_out_run_writes_nothing_and_runs_no_extra() -> None:
    engine = _engine(fence=None)
    ran: list[str] = []

    async def extra(_conn: Any) -> None:
        ran.append("extra")

    with pytest.raises(FencedError):
        await _finish(engine, "llm_refusal", extra=extra)

    assert engine.conn.names == ["set_org", "_FENCE"]
    assert ran == []
    assert (engine.committed, engine.rolled_back) == (0, 1)


async def test_the_fence_uses_the_claims_ids_and_scopes_the_org_first() -> None:
    engine = _engine()
    claim = _claim()

    await queue.succeed(engine, claim)  # type: ignore[arg-type]

    (set_org, set_params), (fence, fence_params), (update, update_params) = engine.conn.log
    assert (set_org, fence, update) == ("set_org", "_FENCE", "_JOB_SUCCEEDED")
    assert set_params == {"org": str(claim.org_id)}
    expected = {
        "job": claim.job_id,
        "org": claim.org_id,
        "me": claim.worker_id,
        "token": claim.lock_token,
    }
    assert fence_params == update_params == expected


async def test_a_job_update_that_changes_no_row_is_fenced_and_rolled_back() -> None:
    engine = _engine(job_rowcount=0)

    with pytest.raises(FencedError):
        await queue.succeed(engine, _claim())  # type: ignore[arg-type]

    assert engine.rolled_back == 1


_HOOK_SELECT = hook_statement("select 1")


async def test_extra_runs_in_a_savepoint_after_the_fence_and_before_the_job_update() -> None:
    engine = _engine()
    seen: list[object] = []

    async def extra(session: Any) -> None:
        seen.append(session)
        await session.execute(_HOOK_SELECT)

    await queue.succeed(engine, _claim(), extra=extra)  # type: ignore[arg-type]

    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_XID",
        "savepoint",
        "extra",
        "_XID",
        "release",
        "_JOB_SUCCEEDED",
    ]
    assert [type(s) for s in seen] == [HookSession]  # never the connection
    assert engine.committed == 1


async def test_start_needs_a_received_or_extracting_document() -> None:
    engine = _engine(doc_rowcount=0)

    with pytest.raises(queue.DocumentStateError):
        await queue.start(engine, _claim())  # type: ignore[arg-type]

    assert engine.conn.names == ["set_org", "_FENCE", "_DOC_START"]
    assert engine.rolled_back == 1


# ===== backoff =====
def test_backoff_is_seeded_and_exact() -> None:
    # Pinned: a changed base, factor, exponent or jitter range moves these numbers.
    rng = _seeded(12345)

    assert queue.backoff_seconds(1, rng) == pytest.approx(28.999438470544092)
    assert queue.backoff_seconds(2, rng) == pytest.approx(96.48812013393928)


@pytest.mark.parametrize(("attempts", "base"), [(1, 30.0), (2, 120.0), (3, 480.0)])
def test_backoff_stays_within_20_percent(attempts: int, base: float) -> None:
    rng = _seeded(7)
    draws = [queue.backoff_seconds(attempts, rng) for _ in range(1000)]

    assert base * 0.8 <= min(draws) < base * 0.85
    assert base * 1.15 < max(draws) <= base * 1.2


# ===== outcomes =====
async def test_transient_with_an_attempt_left_requeues_with_the_backoff() -> None:
    engine = _engine(fence=Row(attempts=2, max_attempts=3))

    applied = await _finish(engine, "llm_unavailable", rng=_seeded(5))

    assert applied is ErrorClass.TRANSIENT
    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_JOB_REQUEUE_TRANSIENT",
        "_EXTRACTION_FAILED",
    ]
    params = engine.conn.log[2][1]
    assert params["code"] == engine.conn.log[3][1]["code"] == "llm_unavailable"
    assert params["delay"] == pytest.approx(queue.backoff_seconds(2, _seeded(5)))


async def test_transient_at_the_last_attempt_is_final_with_that_code() -> None:
    engine = _engine(fence=Row(attempts=3, max_attempts=3))

    applied = await _finish(engine, "llm_rate_limited")

    assert applied is ErrorClass.FINAL
    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_JOB_FAILED",
        "_DOC_FAILED",
        "_EXTRACTION_FAILED",
    ]
    assert [p.get("code") for _, p in engine.conn.log[2:]] == ["llm_rate_limited"] * 3


async def test_final_fails_the_job_and_the_document() -> None:
    engine = _engine()

    applied = await _finish(engine, "source_mismatch")

    assert applied is ErrorClass.FINAL
    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_JOB_FAILED",
        "_DOC_FAILED",
        "_EXTRACTION_FAILED",
    ]


async def test_configuration_requeues_and_logs_the_code_only() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    engine = _engine(fence=Row(attempts=1, requeues=19))

    applied = await _finish(engine, "llm_auth")

    assert applied is ErrorClass.CONFIGURATION
    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_JOB_REQUEUE_CONFIGURATION",
        "_EXTRACTION_FAILED",
    ]
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [(line["event"], line["code"]) for line in lines] == [
        ("worker.config_error", "llm_auth")
    ]


async def test_deferred_requeues_and_marks_the_document() -> None:
    engine = _engine()

    applied = await _finish(engine, "spend_limit_reached")

    assert applied is ErrorClass.DEFERRED
    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_JOB_REQUEUE_DEFERRED",
        "_DOC_DEFERRED",
        "_EXTRACTION_FAILED",
    ]
    assert engine.conn.log[-1][1]["code"] == "spend_limit_reached"


@pytest.mark.parametrize("code", ["llm_config", "spend_limit_reached"])
async def test_at_the_requeue_cap_the_run_is_final(code: str) -> None:
    engine = _engine(fence=Row(attempts=1, requeues=queue.MAX_REQUEUES))

    applied = await _finish(engine, code)

    assert applied is ErrorClass.FINAL
    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_JOB_FAILED",
        "_DOC_FAILED",
        "_EXTRACTION_FAILED",
    ]
    assert {p.get("code") for _, p in engine.conn.log[2:]} == {"requeue_limit_reached"}


async def test_transient_requeues_ignore_the_requeue_cap() -> None:
    engine = _engine(fence=Row(attempts=1, requeues=queue.MAX_REQUEUES))

    assert await _finish(engine, "db_unavailable") is ErrorClass.TRANSIENT


async def test_an_unknown_code_touches_no_row() -> None:
    engine = _engine()

    with pytest.raises(UnknownErrorCodeError):
        await _finish(engine, "made_up_code")

    assert engine.conn.log == []


async def test_a_code_with_text_touches_no_row() -> None:
    engine = _engine()

    with pytest.raises(ValueError, match="lower-case words"):
        await _finish(engine, "ACME 123 Main St")

    assert engine.conn.log == []


# ===== the tick: every exception becomes a code =====
@dataclass
class TickWorld:
    claim: Claim | None = field(default_factory=_claim)
    calls: list[Any] = field(default_factory=list)
    finish_error: BaseException | None = None
    start_error: BaseException | None = None
    succeed_error: BaseException | None = None


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> TickWorld:
    import app.worker as worker

    world = TickWorld()

    async def claim(_engine: Any, worker_id: str, lease: int) -> Claim | None:
        world.calls.append(("claim", worker_id, lease))
        return world.claim

    async def start(_engine: Any, _claim: Claim) -> None:
        world.calls.append(("start",))
        if world.start_error is not None:
            raise world.start_error

    async def succeed(_engine: Any, _claim: Claim, *, extra: Any) -> None:
        world.calls.append(("succeed", extra))
        if world.succeed_error is not None:
            raise world.succeed_error
        if world.finish_error is not None:
            raise world.finish_error

    async def finish(
        _engine: Any, _claim: Claim, code: str, *, rng: Any, extra: Any = None
    ) -> None:
        world.calls.append(("finish", code))
        if world.finish_error is not None:
            raise world.finish_error

    monkeypatch.setattr(worker, "claim", claim)
    monkeypatch.setattr(worker, "start", start)
    monkeypatch.setattr(worker, "succeed", succeed)
    monkeypatch.setattr(worker, "finish_with_code", finish)
    return world


def _tick(step: Any) -> Any:
    return make_queue_tick(object(), "host-1-0a1b2c3d", 1500, {"extract_document": step})  # type: ignore[arg-type]


async def test_no_job_means_an_idle_tick(world: TickWorld) -> None:
    world.claim = None

    async def step(*_: Any) -> Outcome:
        raise AssertionError("no step without a job")

    assert await _tick(step)() is False
    assert world.calls == [("claim", "host-1-0a1b2c3d", 1500)]


async def test_success_starts_runs_and_succeeds(world: TickWorld) -> None:
    async def extra(_conn: Any) -> None:
        return None

    async def step(*_: Any) -> Outcome:
        world.calls.append(("step",))
        return Outcome(extra=extra)

    assert await _tick(step)() is True
    assert [c[0] for c in world.calls] == ["claim", "start", "step", "succeed"]
    assert world.calls[-1] == ("succeed", extra)


@pytest.mark.parametrize(
    ("raised", "code"),
    [
        (JobError("source_missing"), "source_missing"),
        (DBAPIError("select 1", {}, Exception("connection reset")), "db_unavailable"),
        (RuntimeError("ACME 123 Main St $4.50"), "internal_error"),
        (KeyError("ACME"), "internal_error"),
    ],
)
async def test_a_failing_step_ends_with_a_code_never_its_text(
    world: TickWorld, raised: BaseException, code: str
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)

    async def step(*_: Any) -> Outcome:
        raise raised

    assert await _tick(step)() is True
    assert world.calls[-1] == ("finish", code)
    assert "ACME" not in stream.getvalue()
    assert "connection reset" not in stream.getvalue()


async def test_an_unknown_outcome_code_ends_internal_error(world: TickWorld) -> None:
    async def step(*_: Any) -> Outcome:
        return Outcome(code="not_a_known_code")

    await _tick(step)()

    assert world.calls[-1] == ("finish", "internal_error")


async def test_a_job_type_without_a_step_ends_internal_error_without_starting(
    world: TickWorld,
) -> None:
    world.claim = Claim(**{**vars(_claim()), "type": "something_else"})

    async def step(*_: Any) -> Outcome:
        raise AssertionError("wrong step")

    await _tick(step)()

    assert [c[0] for c in world.calls] == ["claim", "finish"]
    assert world.calls[-1] == ("finish", "internal_error")


async def test_fenced_at_start_stops_the_run_without_a_write(world: TickWorld) -> None:
    world.start_error = FencedError()

    async def step(*_: Any) -> Outcome:
        raise AssertionError("no step after a fence")

    assert await _tick(step)() is True
    assert [c[0] for c in world.calls] == ["claim", "start"]


@pytest.mark.parametrize("code", [None, "llm_auth"], ids=["succeed", "finish"])
async def test_fenced_at_the_final_write_ends_the_tick_quietly(
    world: TickWorld, code: str | None
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    world.finish_error = FencedError()

    async def step(*_: Any) -> Outcome:
        return Outcome(code=code)

    assert await _tick(step)() is True
    assert [c[0] for c in world.calls][-1] == ("succeed" if code is None else "finish")
    # The fence already logged `worker.fenced`; the tick adds nothing (no tick_failed).
    assert stream.getvalue() == "" or all(
        "error" not in json.loads(line) for line in stream.getvalue().splitlines()
    )


async def test_a_failed_final_write_is_logged_by_class_and_left_to_the_lease(
    world: TickWorld,
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    world.finish_error = DBAPIError("update", {}, Exception("ACME secret"))

    async def step(*_: Any) -> Outcome:
        return Outcome()

    assert await _tick(step)() is True
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [(line["event"], line["error"]) for line in lines if "error" in line] == [
        ("worker.finish_failed", "DBAPIError")
    ]
    assert "ACME" not in stream.getvalue()


# ===== `sec` PR 12 M-2 + M1-EXTRA-COMMIT: the extra hook fails closed (plan D1) =====
@pytest.mark.parametrize(
    "raised",
    [ValueError("ACME 123 Main St"), DBAPIError("insert", {}, Exception("ACME 123 Main St"))],
    ids=["bug", "db-error"],
)
@pytest.mark.parametrize("ending", ["succeed", "finish"])
async def test_a_failing_extra_rolls_back_alone_and_the_run_ends_internal_error(
    raised: BaseException, ending: str
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    engine = _engine()

    async def extra(session: Any) -> None:
        await session.execute(_HOOK_SELECT)
        raise raised

    if ending == "succeed":
        await queue.succeed(engine, _claim(), extra=extra)  # type: ignore[arg-type]
    else:
        assert await _finish(engine, "llm_refusal", extra=extra) is ErrorClass.FINAL

    # Same transaction, same fence: the savepoint is rolled back, then internal_error
    # for the job, the document and the running extraction (lock order).
    assert engine.conn.names == [
        "set_org",
        "_FENCE",
        "_XID",
        "savepoint",
        "extra",
        "rollback_to",
        "_XID",
        "_JOB_FAILED",
        "_DOC_FAILED",
        "_EXTRACTION_FAILED",
    ]
    codes = [params.get("code") for name, params in engine.conn.log if name.endswith("FAILED")]
    assert codes == ["internal_error"] * 3
    assert (engine.committed, engine.rolled_back) == (1, 0)
    assert "ACME" not in stream.getvalue()
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [(line["event"], line.get("error")) for line in lines] == [
        ("worker.extra_failed", type(raised).__name__)
    ]


@pytest.mark.parametrize("bad", [TextClause("commit"), "commit", "end"], ids=repr)
async def test_a_hook_can_run_only_hook_statements(bad: object) -> None:
    engine = _engine()

    async def extra(session: Any) -> None:
        await session.execute(bad)

    await queue.succeed(engine, _claim(), extra=extra)  # type: ignore[arg-type]

    assert "extra" not in engine.conn.names  # nothing reached the connection
    assert engine.conn.names[-3:] == ["_JOB_FAILED", "_DOC_FAILED", "_EXTRACTION_FAILED"]


@pytest.mark.parametrize("attribute", ["commit", "rollback", "begin", "begin_nested", "close"])
async def test_a_hook_session_has_no_transaction_control(attribute: str) -> None:
    engine = _engine()

    async def extra(session: Any) -> None:
        await getattr(session, attribute)()

    await queue.succeed(engine, _claim(), extra=extra)  # type: ignore[arg-type]

    assert engine.conn.names[-3:] == ["_JOB_FAILED", "_DOC_FAILED", "_EXTRACTION_FAILED"]


async def test_a_kept_session_is_dead_after_the_hook_returns() -> None:
    engine = _engine()
    kept: list[Any] = []

    async def extra(session: Any) -> None:
        kept.append(session)

    await queue.succeed(engine, _claim(), extra=extra)  # type: ignore[arg-type]
    before = list(engine.conn.names)

    with pytest.raises(HookSessionClosedError):
        await kept[0].execute(_HOOK_SELECT)
    assert engine.conn.names == before


@pytest.mark.parametrize("ending", ["succeed", "finish"])
@pytest.mark.parametrize("how", ["transaction-closed", "new-xid", "savepoint-gone"])
async def test_a_transaction_that_ended_under_the_hook_is_fenced(ending: str, how: str) -> None:
    # Backstop, detection only: a SQL COMMIT leaves in_transaction() True (probe P2), so the
    # transaction id is what shows it.
    stream = io.StringIO()
    configure_logging(stream=stream)
    engine = _engine(xids=["100", "101"] if how == "new-xid" else ["100"])

    async def extra(_session: Any) -> None:
        if how == "transaction-closed":
            engine.conn.open = False
        elif how == "savepoint-gone":
            engine.conn.savepoints[-1].is_active = False

    with pytest.raises(FencedError):
        if ending == "succeed":
            await queue.succeed(engine, _claim(), extra=extra)  # type: ignore[arg-type]
        else:
            await _finish(engine, "llm_refusal", extra=extra)

    assert not any(
        name.startswith(("_JOB_", "_DOC_", "_EXTRACTION_")) for name in engine.conn.names
    )
    assert "release" not in engine.conn.names
    assert engine.rolled_back == 1
    assert "worker.extra_ended_transaction" in stream.getvalue()


@pytest.mark.parametrize("ending", ["succeed", "finish"])
async def test_a_fenced_error_from_the_hook_stops_the_run_without_internal_error(
    ending: str,
) -> None:
    # A hook that learns the run lost its job raises FencedError: the run stops and the
    # transaction rolls back. It is never caught as a hook failure, which would write
    # internal_error over a job this run no longer owns.
    engine = _engine()

    async def extra(_session: Any) -> None:
        raise FencedError

    with pytest.raises(FencedError):
        if ending == "succeed":
            await queue.succeed(engine, _claim(), extra=extra)  # type: ignore[arg-type]
        else:
            await _finish(engine, "llm_refusal", extra=extra)

    assert not any(
        name.startswith(("_JOB_", "_DOC_", "_EXTRACTION_")) for name in engine.conn.names
    )
    assert "release" not in engine.conn.names
    assert (engine.committed, engine.rolled_back) == (0, 1)


# ===== Q-PR14-5: a run that doesn't succeed fails its running extraction =====
@pytest.mark.parametrize(
    ("code", "attempts", "requeues", "applied", "doc"),
    [
        ("source_missing", 1, 0, "source_missing", "_DOC_FAILED"),
        ("db_unavailable", 1, 0, "db_unavailable", None),
        ("db_unavailable", 3, 0, "db_unavailable", "_DOC_FAILED"),
        ("llm_config", 1, 0, "llm_config", None),
        ("llm_config", 1, 20, "requeue_limit_reached", "_DOC_FAILED"),
        ("spend_limit_reached", 1, 0, "spend_limit_reached", "_DOC_DEFERRED"),
    ],
)
async def test_every_non_success_end_fails_the_running_extraction_last(
    code: str, attempts: int, requeues: int, applied: str, doc: str | None
) -> None:
    engine = _engine(fence=Row(attempts=attempts, requeues=requeues))
    claim = _claim()

    await queue.finish_with_code(engine, claim, code, rng=_seeded(1))  # type: ignore[arg-type]

    name, params = engine.conn.log[-1]
    assert name == "_EXTRACTION_FAILED"
    assert params == {"org": claim.org_id, "job": claim.job_id, "code": applied}
    assert [n for n in engine.conn.names if n.startswith("_DOC_")] == ([doc] if doc else [])


def test_the_extraction_fail_is_scoped_to_this_jobs_running_row() -> None:
    sql = queue._EXTRACTION_FAILED.text
    assert sql.startswith("update public.extractions e set status = 'failed', error_code = :code,")
    assert sql.endswith(" where e.org_id = :org and e.job_id = :job and e.status = 'running'")


async def test_success_never_touches_the_extraction_from_the_queue() -> None:
    engine = _engine()
    await queue.succeed(engine, _claim())  # type: ignore[arg-type]
    assert "_EXTRACTION_FAILED" not in engine.conn.names


async def test_an_unexpected_error_at_the_final_write_is_logged_by_class(
    world: TickWorld,
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    world.finish_error = KeyError("ACME")

    async def step(*_: Any) -> Outcome:
        return Outcome()

    assert await _tick(step)() is True
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [(line["event"], line["error"]) for line in lines if "error" in line] == [
        ("worker.finish_failed", "KeyError")
    ]
    assert "ACME" not in stream.getvalue()


# ===== `sec` PR 12 L-3: only an unavailable DB is transient =====
class _DriverError(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("ACME detail")
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("state", "code"),
    [
        (None, "db_unavailable"),
        ("08006", "db_unavailable"),
        ("57P01", "db_unavailable"),
        ("53300", "db_unavailable"),
        ("57014", "db_unavailable"),
        ("55P03", "db_unavailable"),
        ("40001", "db_unavailable"),
        ("40P01", "db_unavailable"),
        ("42501", "internal_error"),
        ("23514", "internal_error"),
        ("P0400", "internal_error"),
        ("42P01", "internal_error"),
    ],
)
async def test_a_db_error_in_a_step_is_transient_only_when_the_db_is_unavailable(
    world: TickWorld, state: str | None, code: str
) -> None:
    async def step(*_: Any) -> Outcome:
        raise DBAPIError("select 1", {}, _DriverError(state))

    await _tick(step)()

    assert world.calls[-1] == ("finish", code)
