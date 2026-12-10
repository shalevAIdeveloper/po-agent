"""The worker must be exec'ed (ADR 0012, ADR 0013 "Process hardening", plan D6).

A shell or launcher left as the worker's parent keeps a copy of its environment (the
database URL, the Supabase and LLM keys) in a process nothing else needs. Railway runs a
Dockerfile service's start command in exec form, so `python -m app.worker` should be PID 1
(parent PPID 0, the container runtime). That isn't documented for every case, so the
worker checks it at startup, on Linux and only when deployed:
  - it always logs `worker.process` with its pid and its parent's name (no environment);
  - a shell parent (sh, dash, bash, ash), or a parent it can't name, is refused:
    `worker.not_exec` (pid, ppid, parent, reason) and exit EXIT_NOT_EXEC (fail closed,
    Q-PR11-7; `sec`).
PPID 0 or any other parent passes. A parent may exit between the two reads, so an unreadable
one is read once more, PPID included. The new parent gets the same rule: PPID 1 is no free
pass, because PID 1 can itself be a shell.
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import structlog

from app.config import is_deployed

log = structlog.get_logger(__name__)

SHELLS = frozenset({"sh", "dash", "bash", "ash"})
EXIT_NOT_EXEC = 3
PROC = Path("/proc")


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    ppid: int
    # The parent's comm (process name, at most 15 characters); None for PPID 0 or unreadable.
    parent: str | None


def parse_stat(stat: str) -> tuple[int, int]:
    """(pid, ppid) from /proc/<pid>/stat.

    comm may hold spaces or parens, so the fields are read after the last ')'.
    """
    pid = int(stat.split(" ", 1)[0])
    fields = stat[stat.rindex(")") + 1 :].split()
    return pid, int(fields[1])


def read_process_info(proc: Path = PROC) -> ProcessInfo:
    pid, ppid = parse_stat((proc / "self" / "stat").read_text(encoding="utf-8", errors="replace"))
    parent: str | None = None
    if ppid != 0:
        try:
            parent = (
                (proc / str(ppid) / "comm").read_text(encoding="utf-8", errors="replace").strip()
            )
        except OSError:
            parent = None
    return ProcessInfo(pid=pid, ppid=ppid, parent=parent or None)


def check_exec(
    *,
    platform: str | None = None,
    deployed: bool | None = None,
    read: Callable[[], ProcessInfo] = read_process_info,
) -> None:
    """Exits with EXIT_NOT_EXEC under a shell or unreadable parent (Linux, deployed)."""
    platform = sys.platform if platform is None else platform
    deployed = is_deployed() if deployed is None else deployed
    if platform != "linux" or not deployed:
        return
    info = read()
    if info.ppid != 0 and info.parent is None:
        info = read()
    log.info("worker.process", pid=info.pid, parent=info.parent)
    if info.ppid == 0:
        return
    if info.parent is None:
        reason = "parent_unreadable"
    elif info.parent in SHELLS:
        reason = "shell_parent"
    else:
        return
    log.error("worker.not_exec", pid=info.pid, ppid=info.ppid, parent=info.parent, reason=reason)
    raise SystemExit(EXIT_NOT_EXEC)
