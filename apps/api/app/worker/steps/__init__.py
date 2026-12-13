"""The steps the worker can run, by job type (plan D3, Q-PR12-4).

Empty until PR 14 registers `extract_document`. With EXTRACTION_ENABLED=true and no step,
the worker refuses to start (`worker.no_step`) rather than claim jobs it can't run.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from sqlalchemy.ext.asyncio import AsyncEngine

from app.worker.queue import Claim, Extra


@dataclass(frozen=True)
class Outcome:
    """How a step ended: `code` None is success. `extra` runs inside the fenced write."""

    code: str | None = None
    extra: Extra | None = None


# A step does its I/O with no transaction open and raises JobError(code) on a known failure.
Step = Callable[[AsyncEngine, Claim], Awaitable[Outcome]]

STEPS: Final[Mapping[str, Step]] = MappingProxyType({})
