import asyncio
import io
import json
import os
import re
from collections.abc import Mapping
from decimal import Decimal

import pytest
from pydantic import SecretStr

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
    # The class name only, no traceback: it can carry document text (Q-PR12-7).
    assert lines[1]["error"] == "RuntimeError"
    assert "exception" not in lines[1]
    assert "exc_info" not in lines[1]
    # log.exception would add the sanitised traceback (exc_type, exc_frames): not wanted either.
    assert "exc_type" not in lines[1]
    assert "exc_frames" not in lines[1]
    assert "ACME" not in stream.getvalue()


async def test_a_busy_tick_looks_for_the_next_job_without_waiting() -> None:
    stop = asyncio.Event()
    calls = 0

    async def tick() -> bool:
        nonlocal calls
        calls += 1
        if calls == 3:
            stop.set()
        return True

    # A 60 s poll interval would time out if a busy tick still waited.
    ticks = await asyncio.wait_for(run_worker(stop, tick=tick, poll_interval=60), timeout=2)

    assert ticks == 3


async def test_ticks_never_overlap() -> None:
    # One job at a time per process (ADR 0013, M1-PARSE-LOAD).
    stop = asyncio.Event()
    running = peak = calls = 0

    async def tick() -> bool:
        nonlocal running, peak, calls
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        calls += 1
        if calls == 5:
            stop.set()
        return True

    await run_worker(stop, tick=tick, poll_interval=0.01)

    assert peak == 1


async def test_stop_interrupts_poll_wait() -> None:
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(0.05, stop.set)

    # A 60s poll interval would hang the test if setting `stop` did not wake the wait.
    ticks = await asyncio.wait_for(run_worker(stop, poll_interval=60), timeout=2)

    assert ticks == 1


SECRET_VALUE = "sb_secret_" + "workertestvalue0123456789"
WORKER_SETTINGS: dict[str, object] = {
    "extraction_daily_cost_limit_usd": Decimal(5),
    "supabase_url": "http://127.0.0.1:54321",
    "supabase_secret_key": SecretStr(SECRET_VALUE),
    "llm_provider": "fake",
    "llm_extraction_model": "claude-sonnet-5-5",
    "llm_mapping_model": "claude-sonnet-5-5",
}


# ===== entry point: the P4 scan, then the exec check, then the loop (plan D5, D6) =====
class _Recorder:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, enabled: bool = True) -> None:
        from app.worker import __main__ as entry

        self.calls: list[str] = []
        self.entry = entry
        self.enabled = enabled
        self.url = "postgresql://po_worker:pw@127.0.0.1:54322/postgres"
        self.session_is_worker = True
        self.login_error: BaseException | None = None
        self.worker_settings: dict[str, object] = dict(WORKER_SETTINGS)
        monkeypatch.setattr(entry, "get_engine", self._engine)
        monkeypatch.setattr(entry, "db_user_is_worker", self._db_user)
        monkeypatch.setattr(entry, "STEPS", {"extract_document": self._factory})
        monkeypatch.setattr(entry, "_storage", self._storage)
        monkeypatch.setattr(entry, "_deps", self._deps)
        monkeypatch.setattr(entry, "make_queue_tick", self._make_tick)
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
        return Settings(
            _env_file=None,
            app_env=AppEnv.LOCAL,
            extraction_enabled=self.enabled,
            database_url=SecretStr(self.url),
            **self.worker_settings,
        )

    def _engine(self) -> object:
        self.calls.append("engine")
        return object()

    async def _db_user(self, _engine: object) -> bool:
        self.calls.append("identity")
        if self.login_error is not None:
            raise self.login_error
        return self.session_is_worker

    async def _step(self, _engine: object, _claim: object) -> object:
        raise AssertionError("no step runs in these tests")

    def _factory(self, deps: object) -> object:
        assert deps == "deps"
        self.calls.append("step")
        return self._step

    def _storage(self, _settings: Settings) -> object:
        self.calls.append("storage")
        recorder = self

        class _Storage:
            async def aclose(self) -> None:
                recorder.calls.append("storage_closed")

        return _Storage()

    def _deps(self, _settings: Settings, _storage: object) -> object:
        self.calls.append("deps")
        return "deps"

    def _make_tick(self, _engine: object, worker: str, lease: int, steps: object) -> object:
        self.calls.append("tick")
        assert re.fullmatch(r"[a-z0-9-]{1,64}", worker)
        assert lease == 1500
        assert steps == {"extract_document": self._step}
        return lambda: None

    async def _run(self, _stop: asyncio.Event, *, tick: object, poll_interval: float) -> int:
        self.calls.append("run")
        return 0

    async def _dispose(self) -> None:
        self.calls.append("dispose")


def test_main_scans_first_then_checks_exec_then_runs(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(monkeypatch)

    recorder.entry.main()

    assert recorder.calls == [
        "scan",
        "settings",
        "logging",
        "exec",
        "engine",
        "identity",
        "storage",
        "deps",
        "step",
        "tick",
        "run",
        "storage_closed",
        "dispose",
    ]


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


# ===== kill switch and identity (PR 12 plan D5, Q-PR12-4/5) =====
def _log_stream() -> io.StringIO:
    stream = io.StringIO()
    configure_logging(stream=stream)
    return stream


def _events(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_disabled_opens_no_connection_and_waits_for_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncpg
    from sqlalchemy.ext import asyncio as sa_asyncio

    from app import db

    recorder = _Recorder(monkeypatch, enabled=False)

    def no_database(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("the kill switch must not touch the database")

    monkeypatch.setattr(recorder.entry, "get_engine", no_database)
    monkeypatch.setattr(db, "create_async_engine", no_database)
    monkeypatch.setattr(sa_asyncio, "create_async_engine", no_database)
    monkeypatch.setattr(asyncpg, "connect", no_database)
    monkeypatch.setattr(recorder.entry, "install_stop_handlers", lambda stop: stop.set())
    stream = _log_stream()

    recorder.entry.main()

    assert recorder.calls == ["scan", "settings", "logging", "exec", "dispose"]
    assert [e["event"] for e in _events(stream)] == ["worker.disabled", "worker.stopped"]


def test_disabled_idles_until_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(monkeypatch, enabled=False)
    stopped: list[asyncio.Event] = []

    def later(stop: asyncio.Event) -> None:
        stopped.append(stop)
        asyncio.get_running_loop().call_later(0.05, stop.set)

    monkeypatch.setattr(recorder.entry, "install_stop_handlers", later)

    recorder.entry.main()

    assert stopped and stopped[0].is_set()
    assert "run" not in recorder.calls


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://po_api:pw-canary@127.0.0.1:54322/postgres",
        "postgresql://postgres:pw-canary@127.0.0.1:54322/postgres",
        "postgresql://po_worker_x:pw-canary@127.0.0.1:54322/postgres",
    ],
)
def test_a_url_user_other_than_po_worker_exits_4_before_connecting(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    recorder = _Recorder(monkeypatch)
    recorder.url = url
    stream = _log_stream()

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == recorder.entry.EXIT_WRONG_DB_USER == 4
    assert recorder.calls == ["scan", "settings", "logging", "exec", "dispose"]
    events = _events(stream)
    assert [(e["event"], e["check"]) for e in events] == [("worker.wrong_db_user", "url")]
    assert "canary" not in stream.getvalue()
    assert "po_api" not in stream.getvalue()


def test_a_session_that_is_not_po_worker_exits_4(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(monkeypatch)
    recorder.session_is_worker = False
    stream = _log_stream()

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == 4
    assert recorder.calls == [
        "scan",
        "settings",
        "logging",
        "exec",
        "engine",
        "identity",
        "dispose",
    ]
    assert [(e["event"], e["check"]) for e in _events(stream)] == [
        ("worker.wrong_db_user", "session")
    ]


def test_no_registered_step_exits_5_before_any_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(monkeypatch)
    monkeypatch.setattr(recorder.entry, "STEPS", {})
    stream = _log_stream()

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == recorder.entry.EXIT_NO_STEP == 5
    assert "tick" not in recorder.calls
    assert [e["event"] for e in _events(stream)] == ["worker.no_step"]


def test_extract_document_is_registered() -> None:
    from app.worker.steps import STEPS
    from app.worker.steps.extract_document import make_extract_step

    assert dict(STEPS) == {"extract_document": make_extract_step}


@pytest.mark.parametrize(
    ("unset", "name"),
    [
        ("extraction_daily_cost_limit_usd", "EXTRACTION_DAILY_COST_LIMIT_USD"),
        ("supabase_url", "SUPABASE_URL"),
        ("supabase_secret_key", "SUPABASE_SECRET_KEY"),
        ("llm_extraction_model", "LLM_EXTRACTION_MODEL"),
    ],
)
def test_a_missing_worker_setting_exits_7_before_connecting(
    monkeypatch: pytest.MonkeyPatch, unset: str, name: str
) -> None:
    recorder = _Recorder(monkeypatch)
    recorder.worker_settings[unset] = None
    stream = _log_stream()

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == recorder.entry.EXIT_CONFIG_MISSING == 7
    assert recorder.calls == ["scan", "settings", "logging", "exec", "dispose"]
    events = _events(stream)
    assert [(e["event"], e["missing"]) for e in events] == [("worker.config_missing", [name])]
    assert SECRET_VALUE not in stream.getvalue()


def _real_provider(recorder: "_Recorder") -> None:
    recorder.worker_settings.update(llm_provider="anthropic", llm_api_key=SecretStr("sk-ant-x"))


def test_a_local_real_provider_exits_8_before_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    # OD-PR15-2: no connection, no claim, no LLM client, so no live call.
    monkeypatch.delenv("ALLOW_LIVE_LLM", raising=False)
    recorder = _Recorder(monkeypatch)
    _real_provider(recorder)
    stream = _log_stream()

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == recorder.entry.EXIT_LIVE_LLM_REFUSED == 8
    assert recorder.calls == ["scan", "settings", "logging", "exec", "dispose"]
    events = _events(stream)
    assert [(e["event"], e["needs"]) for e in events] == [
        ("worker.live_llm_refused", "ALLOW_LIVE_LLM")
    ]
    assert "sk-ant-x" not in stream.getvalue()


def test_allow_live_llm_lets_a_local_real_provider_run(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = _Recorder(monkeypatch)
    _real_provider(recorder)
    recorder.worker_settings["allow_live_llm"] = True

    recorder.entry.main()

    assert "run" in recorder.calls


def test_the_fake_runs_locally_without_allow_live_llm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLOW_LIVE_LLM", raising=False)
    recorder = _Recorder(monkeypatch)

    recorder.entry.main()

    assert "run" in recorder.calls


def test_a_disabled_worker_never_checks_the_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # The kill switch wins: a disabled worker idles whatever the provider.
    monkeypatch.delenv("ALLOW_LIVE_LLM", raising=False)
    recorder = _Recorder(monkeypatch, enabled=False)
    _real_provider(recorder)
    monkeypatch.setattr(recorder.entry, "install_stop_handlers", lambda stop: stop.set())
    stream = _log_stream()

    recorder.entry.main()

    assert recorder.calls == ["scan", "settings", "logging", "exec", "dispose"]
    assert [e["event"] for e in _events(stream)] == ["worker.disabled", "worker.stopped"]


def test_the_real_deps_leave_the_salt_unset_and_share_one_storage() -> None:
    from app.worker import __main__ as entry

    settings = Settings(_env_file=None, app_env=AppEnv.LOCAL, **WORKER_SETTINGS)
    storage = entry._storage(settings)
    deps = entry._deps(settings, storage)

    assert deps.storage is storage
    assert deps.pipeline.document_salt is None
    assert deps.limit_usd == Decimal(5)
    assert deps.max_retries == settings.llm_max_retries
    assert SECRET_VALUE not in repr(storage) + repr(deps)


def test_a_failed_login_exits_6_with_the_class_name_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `sec` PR 12 L-1: the driver's message names the role and the host.
    recorder = _Recorder(monkeypatch)
    recorder.login_error = OSError('password authentication failed for user "po_worker.canaryref"')
    stream = _log_stream()

    with pytest.raises(SystemExit) as exited:
        recorder.entry.main()

    assert exited.value.code == recorder.entry.EXIT_DB_UNREACHABLE == 6
    assert exited.value.__cause__ is None
    assert exited.value.__suppress_context__
    assert [(e["event"], e["error"]) for e in _events(stream)] == [
        ("worker.db_unreachable", "OSError")
    ]
    out, err = capsys.readouterr()
    assert "canaryref" not in stream.getvalue() + out + err


async def test_a_parse_in_a_thread_keeps_the_loop_and_stop_responsive() -> None:
    # Plan P4: the step parses with asyncio.to_thread; a SIGTERM (stop) during it must be
    # seen, and the loop must keep running meanwhile (leases, heartbeats, signals).
    import time

    stop = asyncio.Event()
    beats: list[float] = []

    async def heartbeat() -> None:
        while not stop.is_set():
            beats.append(time.monotonic())
            await asyncio.sleep(0.02)

    async def tick() -> bool:
        asyncio.get_running_loop().call_later(0.05, stop.set)
        await asyncio.to_thread(time.sleep, 0.4)  # stands in for parse_isolated
        return True

    beat = asyncio.create_task(heartbeat())
    started = time.monotonic()
    ticks = await asyncio.wait_for(run_worker(stop, tick=tick, poll_interval=60), timeout=3)
    await beat

    assert ticks == 1  # the running tick finished; no new one started after stop
    assert time.monotonic() - started < 2
    assert len([b for b in beats if b - started < 0.4]) >= 2  # ran during the parse
