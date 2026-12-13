import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable, Mapping

import structlog
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.worker.errors import CLASSES, DB_UNAVAILABLE, INTERNAL_ERROR, JobError
from app.worker.queue import Claim, FencedError, claim, finish_with_code, start, succeed
from app.worker.steps import Outcome, Step

log = structlog.get_logger(__name__)

# A tick returns True when it ran a job: the loop then looks for the next one at once.
Tick = Callable[[], Awaitable[bool | None]]


async def _noop_tick() -> None:
    """Placeholder tick for tests of the loop itself."""


async def run_worker(
    stop: asyncio.Event, *, tick: Tick = _noop_tick, poll_interval: float = 1.0
) -> int:
    """Runs `tick` until `stop` is set, one at a time. Returns the number of ticks run."""
    log.info("worker.started", poll_interval=poll_interval)
    ticks = 0
    while not stop.is_set():
        busy = False
        try:
            busy = bool(await tick())
        except Exception as error:
            # One bad job must not kill the worker. The class name only: a traceback can
            # carry document text (Q-PR12-7).
            log.error("worker.tick_failed", error=type(error).__name__)
        ticks += 1
        if busy:
            continue
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=poll_interval)
    log.info("worker.stopped", ticks=ticks)
    return ticks


def make_queue_tick(
    engine: AsyncEngine,
    worker_id: str,
    lease_seconds: int,
    steps: Mapping[str, Step],
    *,
    rng: random.Random | None = None,
) -> Tick:
    """One tick: claim a job, run its step with no transaction open, record the outcome."""
    rng = random.SystemRandom() if rng is None else rng

    async def tick() -> bool:
        claimed = await claim(engine, worker_id, lease_seconds)
        if claimed is None:
            return False
        log.info("worker.claimed", job_id=str(claimed.job_id), type=claimed.type)
        outcome = await _run_step(engine, claimed, steps)
        if outcome is None:
            return True  # fenced: this run writes nothing more
        try:
            if outcome.code is None:
                await succeed(engine, claimed, extra=outcome.extra)
            else:
                await finish_with_code(engine, claimed, outcome.code, rng=rng, extra=outcome.extra)
        except FencedError:
            pass  # logged by the fence
        except DBAPIError as error:
            # The lease (25 min) brings the job back; nothing else to do (OD10, R9).
            log.error(
                "worker.finish_failed", job_id=str(claimed.job_id), error=type(error).__name__
            )
        return True

    return tick


async def _run_step(
    engine: AsyncEngine, claimed: Claim, steps: Mapping[str, Step]
) -> Outcome | None:
    """The step's outcome, every exception mapped to a code; None when fenced out."""
    step = steps.get(claimed.type)
    try:
        if step is None:
            raise LookupError("no step for this job type")
        await start(engine, claimed)
        outcome = await step(engine, claimed)
    except FencedError:
        return None
    except JobError as error:
        outcome = Outcome(code=error.code)
    except DBAPIError:
        outcome = Outcome(code=DB_UNAVAILABLE)
    except Exception as error:
        log.error("worker.step_failed", job_id=str(claimed.job_id), error=type(error).__name__)
        return Outcome(code=INTERNAL_ERROR)
    if outcome.code is not None and outcome.code not in CLASSES:
        log.error("worker.unknown_code", job_id=str(claimed.job_id))
        return Outcome(code=INTERNAL_ERROR)
    return outcome
