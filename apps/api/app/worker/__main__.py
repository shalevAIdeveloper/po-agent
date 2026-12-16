"""Entry point: `python -m app.worker`.

Order (PR 11 plan D5, D6; PR 12 plan D5): the P4 secret scan first, before Settings and
before anything logs a value; then Settings and logging; then the exec check (ADR 0012).
Then, with EXTRACTION_ENABLED=false (the default), `worker.disabled` and nothing more until
SIGTERM: no engine, no connection, no query. With it true: the DB user must be po_worker
(the URL user, then the session; exit 4; exit 6 if it can't log in), a step must be
registered (exit 5; unreachable since PR 14), and only then the queue loop.

PR 14 (plan Q-PR14-6): before any connection, every setting an enabled worker needs must
be set (exit 7, `worker.config_missing` with the names only); the storage and LLM clients
are then built once and shared by every job.

PR 15 (owner decision OD-PR15-2): with APP_ENV=local, a real provider also needs an
explicit ALLOW_LIVE_LLM=1, checked right after the settings (exit 8,
`worker.live_llm_refused`), so a developer's worker never makes a live call by accident.
"""

import asyncio
import os
import signal
from types import FrameType

import structlog
from sqlalchemy.exc import DBAPIError

from app.config import Settings, get_settings, live_llm_refused, missing_worker_settings
from app.db import dispose_engine, get_engine
from app.extraction.pipeline import pipeline_settings
from app.llm.factory import create_llm_client
from app.logging import configure_logging
from app.secret_guard import StartupRefusedError, enforce_no_admin_secrets
from app.worker import make_queue_tick, run_worker
from app.worker.identity import db_user_is_worker, url_user_is_worker, worker_id
from app.worker.process import check_exec
from app.worker.steps import STEPS, ExtractDeps, build_steps
from app.worker.storage import WorkerStorage

log = structlog.get_logger(__name__)

EXIT_STARTUP_REFUSED = 2
# EXIT_NOT_EXEC = 3 lives in app.worker.process.
EXIT_WRONG_DB_USER = 4
EXIT_NO_STEP = 5
EXIT_DB_UNREACHABLE = 6
EXIT_CONFIG_MISSING = 7
EXIT_LIVE_LLM_REFUSED = 8


def install_stop_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            # Windows: the event loop has no signal API, fall back to a plain handler.
            def _handler(_signum: int, _frame: FrameType | None) -> None:
                loop.call_soon_threadsafe(stop.set)

            signal.signal(sig, _handler)


async def _main() -> None:
    enforce_no_admin_secrets(os.environ)
    settings = get_settings()
    configure_logging(settings.log_level)
    try:
        check_exec()
        stop = asyncio.Event()
        install_stop_handlers(stop)
        if not settings.extraction_enabled:
            # The kill switch: no engine is ever created (ADR 0013).
            log.info("worker.disabled")
            await stop.wait()
            log.info("worker.stopped", ticks=0)
            return
        await _run_queue(settings, stop)
    finally:
        await dispose_engine()


def _deps(settings: Settings, storage: WorkerStorage) -> ExtractDeps:
    limit = settings.extraction_daily_cost_limit_usd
    if limit is None:  # checked by missing_worker_settings before this
        raise SystemExit(EXIT_CONFIG_MISSING)
    return ExtractDeps(
        storage=storage,
        llm=create_llm_client(settings),
        # The salt stays unset: a fresh one per extraction (M1-SALT-WORKER).
        pipeline=pipeline_settings(settings),
        limit_usd=limit,
        max_retries=settings.llm_max_retries,
    )


def _storage(settings: Settings) -> WorkerStorage:
    url, key = settings.supabase_url, settings.supabase_secret_key
    if url is None or key is None:  # checked by missing_worker_settings before this
        raise SystemExit(EXIT_CONFIG_MISSING)
    return WorkerStorage.create(url, key)


async def _run_queue(settings: Settings, stop: asyncio.Event) -> None:
    missing = missing_worker_settings(settings)
    if missing:
        # Names only, never a value; nothing is claimed or connected.
        log.error("worker.config_missing", missing=list(missing))
        raise SystemExit(EXIT_CONFIG_MISSING)
    if live_llm_refused(settings):
        # Before any connection or LLM client (OD-PR15-2): no claim, so no live call.
        log.error("worker.live_llm_refused", needs="ALLOW_LIVE_LLM")
        raise SystemExit(EXIT_LIVE_LLM_REFUSED)
    url = settings.database_url.get_secret_value() if settings.database_url else None
    if not url_user_is_worker(url):
        # A leftover po_api URL never logs in (Q-PR11-11). No user name, no URL.
        log.error("worker.wrong_db_user", check="url")
        raise SystemExit(EXIT_WRONG_DB_USER)
    engine = get_engine()
    try:
        is_worker = await db_user_is_worker(engine)
    except (DBAPIError, OSError) as error:
        # A failed login's message names the role and the host: the class name only, and
        # no traceback (`sec` PR 12 L-1).
        log.error("worker.db_unreachable", error=type(error).__name__)
        raise SystemExit(EXIT_DB_UNREACHABLE) from None
    if not is_worker:
        log.error("worker.wrong_db_user", check="session")
        raise SystemExit(EXIT_WRONG_DB_USER)
    if not STEPS:
        log.error("worker.no_step")
        raise SystemExit(EXIT_NO_STEP)
    storage = _storage(settings)
    try:
        steps = build_steps(STEPS, _deps(settings, storage))
        tick = make_queue_tick(engine, worker_id(), settings.worker_lease_seconds, steps)
        await run_worker(stop, tick=tick, poll_interval=settings.worker_poll_interval_seconds)
    finally:
        await storage.aclose()


def main() -> None:
    try:
        asyncio.run(_main())
    except StartupRefusedError:
        # Already logged as `startup.refused` (names only); no traceback, nothing chained.
        raise SystemExit(EXIT_STARTUP_REFUSED) from None


if __name__ == "__main__":
    main()
