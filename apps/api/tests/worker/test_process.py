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
    assert lines[1] == lines[1] | {
        "pid": 42,
        "ppid": 7,
        "parent": shell,
        "reason": "shell_parent",
        "level": "error",
    }
    assert own_keys(lines[1]) == {"pid", "ppid", "parent", "reason"}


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


class Reads:
    """One ProcessInfo per call; a call too many fails the test."""

    def __init__(self, *infos: ProcessInfo) -> None:
        self.left = list(infos)

    def __call__(self) -> ProcessInfo:
        assert self.left, "read /proc more often than expected"
        return self.left.pop(0)


UNREADABLE = ProcessInfo(pid=42, ppid=7, parent=None)


@pytest.mark.parametrize("ppid", [7, 1], ids=["same-parent", "reparented-to-1"])
def test_a_parent_unreadable_twice_fails_closed(ppid: int, stream: io.StringIO) -> None:
    read = Reads(UNREADABLE, ProcessInfo(pid=42, ppid=ppid, parent=None))

    with pytest.raises(SystemExit) as exited:
        check_exec(platform="linux", deployed=True, read=read)

    assert exited.value.code == EXIT_NOT_EXEC
    assert read.left == []
    lines = log_lines(stream)
    assert [line["event"] for line in lines] == ["worker.process", "worker.not_exec"]
    assert lines[1] == lines[1] | {"ppid": ppid, "parent": None, "reason": "parent_unreadable"}


@pytest.mark.parametrize(
    "second",
    [
        ProcessInfo(pid=42, ppid=0, parent=None),
        ProcessInfo(pid=42, ppid=1, parent="tini"),
    ],
    ids=["now-ppid-0", "now-a-named-non-shell"],
)
def test_a_parent_gone_at_the_first_read_is_read_once_more(
    second: ProcessInfo, stream: io.StringIO
) -> None:
    read = Reads(UNREADABLE, second)

    check_exec(platform="linux", deployed=True, read=read)

    assert read.left == []
    lines = log_lines(stream)
    assert [(line["event"], line["parent"]) for line in lines] == [
        ("worker.process", second.parent)
    ]


def test_ppid_0_with_an_unreadable_parent_passes_after_one_read(stream: io.StringIO) -> None:
    # PPID 0 passes without naming a parent: no second read (T0 mutant P2, M1 PR 12).
    read = Reads(ProcessInfo(pid=42, ppid=0, parent=None))

    check_exec(platform="linux", deployed=True, read=read)

    assert read.left == []
    assert [line["event"] for line in log_lines(stream)] == ["worker.process"]


def test_reparented_to_a_shell_as_pid_1_is_refused(stream: io.StringIO) -> None:
    # PID 1 can itself be a shell (`sh -c 'python -m app.worker; ...'`): 1 is no free pass.
    read = Reads(UNREADABLE, ProcessInfo(pid=42, ppid=1, parent="sh"))

    with pytest.raises(SystemExit) as exited:
        check_exec(platform="linux", deployed=True, read=read)

    assert exited.value.code == EXIT_NOT_EXEC
    last = log_lines(stream)[-1]
    assert (last["ppid"], last["parent"], last["reason"]) == (1, "sh", "shell_parent")


def test_a_named_parent_is_read_only_once(stream: io.StringIO) -> None:
    check_exec(
        platform="linux", deployed=True, read=Reads(ProcessInfo(pid=42, ppid=7, parent="python"))
    )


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
