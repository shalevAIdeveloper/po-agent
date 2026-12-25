"""A step's contract (PR 12 plan D3, Q-PR12-4)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from app.worker.queue import Claim, Extra


@dataclass(frozen=True)
class Outcome:
    """How a step ended: `code` None is success. `extra` runs inside the fenced write."""

    code: str | None = None
    extra: Extra | None = None


# A step does its I/O with no transaction open and raises JobError(code) on a known failure.
Step = Callable[[AsyncEngine, Claim], Awaitable[Outcome]]
