import asyncio
import io
import json
import os
from collections.abc import Mapping

import pytest

from app.config import AppEnv, Settings
from app.logging import configure_logging
from app.worker import run_worker


async def test_runs_ticks_until_stopped() -> None:
    stop = asyncio.Event()
    calls = 0

    async def tick() -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            stop.set()

    ticks = await run_worker(stop, tick=tick, poll_interval=0.01)

    assert ticks == 3
    assert calls == 3


async def test_stop_before_start_runs_nothing() -> None:
    stop = asyncio.Event()
    stop.set()

    assert await run_worker(stop, poll_interval=0.01) == 0


async def test_failing_tick_does_not_kill_worker() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    stop = asyncio.Event()
    calls = 0

    async def tick() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("ACME 123 Main St $4.50")
        stop.set()

    ticks = await run_worker(stop, tick=tick, poll_interval=0.01)

    assert ticks == 2
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [line["event"] for line in lines] == [
        "worker.started",
        "worker.tick_failed",
        "worker.stopped",
    ]
    assert lines[1]["exc_type"] == "builtins.RuntimeError"
    assert "ACME" not in stream.getvalue()


async def test_stop_interrupts_poll_wait() -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, stop.set)

    # A 60s poll interval would hang the test if setting `stop` did not wake the wait.
    ticks = await asyncio.wait_for(run_worker(stop, poll_interval=60), timeout=2)

    assert ticks == 1


# ===== entry point: the P4 scan, then the exec check, then the loop (plan D5, D6) =====
class _Recorder:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app.worker import __main__ as entry

        self.calls: list[str] = []
        self.entry = entry
        monkeypatch.setattr(entry, "enforce_no_admin_secrets", self._scan)
        monkeypatch.setattr(entry, "get_settings", self._settings)
        monkeypatch.setattr(entry, "configure_logging", lambda _level: self.calls.append("logging"))
        monkeypatch.setattr(entry, "check_exec", lambda: self.calls.append("exec"))
        monkeypatch.setattr(entry, "install_stop_handlers", lambda _stop: None)
        monkeypatch.setattr(entry, "run_worker", self._run)
        monkeypatch.setattr(entry, "dispose_engine", self._dispose)

    def _scan(self, environ: Mapping[str, str]) -> None:
        assert environ is os.environ
        self.calls.append("scan")

    def _settings(self) -> Settings:
        self.calls.append("settings")
        return Settings(_env_file=None, app_env=AppEnv.LOCAL)

    async def _run(self, _stop: asyncio.Event, *, poll_interval: float) -> int:
        self.calls.append("run")
        return 0

    async def _dispose(self) -> None:
        self.calls.append("dispose")


def test_main_scans_first_then_checks_exec_then_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(monkeypatch)

    recorder.entry.main()

    assert recorder.calls == ["scan", "settings", "logging", "exec", "run", "dispose"]


def test_a_refused_scan_exits_before_settings_with_names_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.secret_guard import enforce_no_admin_secrets

    recorder = _Recorder(monkeypatch)
    monkeypatch.setattr(recorder.entry, "enforce_no_admin_secrets", enforce_no_admin_secrets)
    stream = io.StringIO()
    configure_logging(stream=stream)
    value = "sb_" + "secret_" + "worker-entry-point-value"
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", value)

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == recorder.entry.EXIT_STARTUP_REFUSED != 0
    # No traceback chain is printed (`from None`); the context holds names only anyway.
    assert exited.value.__cause__ is None
    assert exited.value.__suppress_context__
    assert recorder.calls == []
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [(line["event"], line["variables"]) for line in lines] == [
        ("startup.refused", ["SUPABASE_SECRET_KEY"])
    ]
    out, err = capsys.readouterr()
    assert value not in stream.getvalue() + out + err


def test_a_failed_exec_check_stops_before_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(monkeypatch)

    def not_exec() -> None:
        recorder.calls.append("exec")
        raise SystemExit(3)

    monkeypatch.setattr(recorder.entry, "check_exec", not_exec)

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == 3
    assert recorder.calls == ["scan", "settings", "logging", "exec", "dispose"]
