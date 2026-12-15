"""The steps the worker can run, by job type (PR 12 plan D3, Q-PR12-4; PR 14 D6).

Each entry builds its step once from the worker's dependencies (`__main__`), never per job.
With EXTRACTION_ENABLED=true and no step, the worker refuses to start (`worker.no_step`).
"""

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Final

from app.worker.steps.extract_document import ExtractDeps, make_extract_step
from app.worker.steps.types import Outcome, Step

__all__ = ["STEPS", "ExtractDeps", "Outcome", "Step", "StepFactory", "build_steps"]

StepFactory = Callable[[ExtractDeps], Step]

STEPS: Final[Mapping[str, StepFactory]] = MappingProxyType({"extract_document": make_extract_step})


def build_steps(factories: Mapping[str, StepFactory], deps: ExtractDeps) -> dict[str, Step]:
    return {job_type: factory(deps) for job_type, factory in factories.items()}
