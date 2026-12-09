"""Entry point: `python -m app.worker`.

Order (plan D5, D6): the P4 secret scan first, before Settings and before anything logs a
value; then Settings and logging; then the exec check (ADR 0012); then the loop.
"""

import asyncio
import os
import signal
from types import FrameType

from app.config import get_settings
from app.db import dispose_engine
from app.logging import configure_logging
from app.secret_guard import StartupRefusedError, enforce_no_admin_secrets
from app.worker import run_worker
from app.worker.process import check_exec

EXIT_STARTUP_REFUSED = 2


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
        await run_worker(stop, poll_interval=settings.worker_poll_interval_seconds)
    finally:
        await dispose_engine()


def main() -> None:
    try:
        asyncio.run(_main())
    except StartupRefusedError:
        # Already logged as `startup.refused` (names only); no traceback, nothing chained.
        raise SystemExit(EXIT_STARTUP_REFUSED) from None


if __name__ == "__main__":
    main()
