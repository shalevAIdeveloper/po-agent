"""The worker must be exec'ed, never run under a shell that holds its secrets (ADR 0012,
ADR 0013 "Process hardening", plan D6, Q-PR11-7: fail-closed, Linux + deployed only)."""

import io
import json
from pathlib import Path

import pytest

from app.logging import configure_logging
from app.worker.process import (
    EXIT_NOT_EXEC,
    ProcessInfo,
    check_exec,
    parse_stat,
    read_process_info,
)


def log_lines(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def own_keys(line: dict[str, object]) -> set[str]:
    return set(line) - {"event", "level", "logger", "timestamp"}


@pytest.fixture
def stream() -> io.StringIO:
    out = io.StringIO()
    configure_logging(stream=out)
    return out


# ===== /proc parsing =====
def test_parse_stat_reads_pid_and_ppid() -> None:
    assert parse_stat("1 (python) S 0 1 1 0 -1 4194560 1234") == (1, 0)


def test_parse_stat_survives_a_comm_with_spaces_and_parens() -> None:
    assert parse_stat("42 (my (odd) name) R 7 42 42 0") == (42, 7)


def test_read_process_info_from_a_fake_proc(tmp_path: Path) -> None:
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "stat").write_text("42 (python) S 7 42 42 0\n")
    (tmp_path / "7").mkdir()
    (tmp_path / "7" / "comm").write_text("bash\n")

    assert read_process_info(tmp_path) == ProcessInfo(pid=42, ppid=7, parent="bash")


def test_read_process_info_ppid_zero_has_no_parent(tmp_path: Path) -> None:
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "stat").write_text("1 (python) S 0 1 1 0\n")

    assert read_process_info(tmp_path) == ProcessInfo(pid=1, ppid=0, parent=None)


def test_read_process_info_unreadable_parent_is_none(tmp_path: Path) -> None:
    (tmp_path / "self").mkdir()
    (tmp_path / "self" / "stat").write_text("42 (python) S 7 42 42 0\n")

    assert read_process_info(tmp_path) == ProcessInfo(pid=42, ppid=7, parent=None)


# ===== the check =====
@pytest.mark.parametrize("shell", ["sh", "dash", "bash", "ash"])
def test_a_shell_parent_is_refused(shell: str, stream: io.StringIO) -> None:
    info = ProcessInfo(pid=42, ppid=7, parent=shell)

    with pytest.raises(SystemExit) as exited:
        check_exec(platform="linux", deployed=True, read=lambda: info)

    assert exited.value.code == EXIT_NOT_EXEC != 0
    lines = log_lines(stream)
    assert [line["event"] for line in lines] == ["worker.process", "worker.not_exec"]
    assert lines[0]["pid"] == 42 and lines[0]["parent"] == shell
    assert own_keys(lines[0]) == {"pid", "parent"}
    assert lines[1] == lines[1] | {"pid": 42, "ppid": 7, "parent": shell, "level": "error"}
    assert own_keys(lines[1]) == {"pid", "ppid", "parent"}


@pytest.mark.parametrize(
    "info",
    [
        ProcessInfo(pid=1, ppid=0, parent=None),
        ProcessInfo(pid=42, ppid=7, parent="python"),
        ProcessInfo(pid=42, ppid=1, parent="init"),
        ProcessInfo(pid=42, ppid=1, parent="tini"),
    ],
    ids=["pid1-runtime", "python-parent", "init-parent", "tini-parent"],
)
def test_pid1_or_a_non_shell_parent_passes(info: ProcessInfo, stream: io.StringIO) -> None:
    check_exec(platform="linux", deployed=True, read=lambda: info)

    lines = log_lines(stream)
    assert [line["event"] for line in lines] == ["worker.process"]
    assert (lines[0]["pid"], lines[0]["parent"]) == (info.pid, info.parent)
    assert own_keys(lines[0]) == {"pid", "parent"}


def test_an_unknown_parent_fails_closed(stream: io.StringIO) -> None:
    info = ProcessInfo(pid=42, ppid=7, parent=None)

    with pytest.raises(SystemExit) as exited:
        check_exec(platform="linux", deployed=True, read=lambda: info)

    assert exited.value.code == EXIT_NOT_EXEC
    assert [line["event"] for line in log_lines(stream)] == ["worker.process", "worker.not_exec"]


@pytest.mark.parametrize(
    ("platform", "deployed"),
    [("win32", True), ("darwin", True), ("linux", False)],
    ids=["windows", "macos", "linux-not-deployed"],
)
def test_skipped_off_linux_or_not_deployed(
    platform: str, deployed: bool, stream: io.StringIO
) -> None:
    def must_not_read() -> ProcessInfo:
        raise AssertionError("/proc read while the check is skipped")

    check_exec(platform=platform, deployed=deployed, read=must_not_read)

    assert stream.getvalue() == ""


def test_deployed_defaults_to_is_deployed(
    monkeypatch: pytest.MonkeyPatch, stream: io.StringIO
) -> None:
    monkeypatch.setenv("PO_DEPLOYED", "1")
    info = ProcessInfo(pid=42, ppid=7, parent="sh")

    with pytest.raises(SystemExit):
        check_exec(platform="linux", read=lambda: info)

    monkeypatch.delenv("PO_DEPLOYED")
    check_exec(platform="linux", read=lambda: info)  # not deployed: skipped
