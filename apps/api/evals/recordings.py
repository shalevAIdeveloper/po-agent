"""Recorded LLM answers that the runner replays (M1 PR 7, ADR 0015, owner decision Q-PR7-6).

Layout (instead of m1.md's `recordings/<prompt_version>/<model>/`: both are part of the
fingerprint already):

    recordings/run.json                          the settings the recording run used
    recordings/<case>/<fingerprint>.json         a public case's cassettes
    recordings/private/<case>/<fingerprint>.json a private case's (gitignored)

A cassette's name is `StructuredRequest.fingerprint()` (prompt version, schema hash,
model, effort, max tokens, the full system text and the content with image hashes), so a
schema retry has its own cassette, and any change to the prompt or the inputs is a miss.
`run.json` holds the models, token limits and effort, never a key or content: replay
takes them from there, never from the environment, so CI needs no variable.

`check_recordable` is the record guard (Follow-up M1-REC, `sec` L6 of PR 2): a cassette
holds the model's output, which is document data, so only synthetic committed fixtures
may be recorded where git can see them; a private case records only under
`recordings/private/`. The `--record` flag (PR 8) calls it before every write.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.extraction.extract import ExtractionSettings
from app.extraction.pipeline import PipelineSettings
from app.llm.types import Effort
from evals.cases import Case
from evals.generate.meta import CaseMeta

RUN_FILE: Final = "run.json"
RECORDINGS_VERSION: Final = 1
PRIVATE_DIRNAME: Final = "private"
CASSETTE_SUFFIX: Final = ".json"

ModelId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CallSettings(_Model):
    model: ModelId
    max_output_tokens: Annotated[int, Field(ge=1, strict=True)]
    effort: Effort | None

    def settings(self) -> ExtractionSettings:
        return ExtractionSettings(
            model=self.model, max_output_tokens=self.max_output_tokens, effort=self.effort
        )


class RunSettings(_Model):
    recordings_version: Literal[1]
    extraction: CallSettings  # extract_po
    mapping: CallSettings  # map_columns

    def pipeline(self) -> PipelineSettings:
        return PipelineSettings(
            extraction=self.extraction.settings(), mapping=self.mapping.settings()
        )


class RecordingsError(Exception):
    """`run.json` can't be used. Fixed text only, never the file's content."""


class RecordRefusedError(Exception):
    """The record guard refused a write. Fixed text only."""


def case_dir(recordings: Path, case: Case) -> Path:
    """Where a case's cassettes live: `recordings/private/<case>` for a private case."""
    if case.private:
        return recordings / PRIVATE_DIRNAME / case.name
    return recordings / case.name


def has_recording(recordings: Path, case: Case) -> bool:
    """A cheap check before parsing: the case's folder is a real directory inside the
    recordings root (not a symlink) and holds at least one cassette."""
    folder = case_dir(recordings, case)
    if not folder.is_dir() or folder.is_symlink():
        return False
    if not folder.resolve().is_relative_to(recordings.resolve()):
        return False
    return any(p.is_file() and p.suffix == CASSETTE_SUFFIX for p in folder.iterdir())


def read_run(recordings: Path) -> RunSettings | None:
    """None if there is no `run.json`; `RecordingsError` if it is unusable."""
    path = recordings / RUN_FILE
    if not path.is_file():
        return None
    try:
        return RunSettings.model_validate_json(path.read_bytes())
    except (OSError, ValidationError):
        raise RecordingsError("recordings/run.json is invalid") from None


def write_run(recordings: Path, settings: RunSettings) -> None:
    recordings.mkdir(parents=True, exist_ok=True)
    text = json.dumps(settings.model_dump(mode="json"), indent=2) + "\n"
    (recordings / RUN_FILE).write_text(text, encoding="utf-8", newline="\n")


def check_recordable(
    case: Case, meta: CaseMeta | None, target: Path, *, recordings: Path, fixtures: Path
) -> None:
    """Refuse a cassette write that could put document data where git sees it.

    - A private case writes only under `recordings/private/`.
    - A public case needs a `meta.json` with `synthetic: true`, must sit under the
      committed `fixtures/` root but outside `fixtures/private/`, and writes under
      `recordings/` but outside `recordings/private/`.
    """
    private_recordings = (recordings / PRIVATE_DIRNAME).resolve()
    where = target.resolve()
    if case.private:
        if not where.is_relative_to(private_recordings):
            raise RecordRefusedError("a private case records only under recordings/private/")
        return
    if meta is None or meta.synthetic is not True:
        raise RecordRefusedError("a public case needs a meta.json with synthetic: true")
    path = case.path.resolve()
    if not path.is_relative_to(fixtures.resolve()) or path.is_relative_to(
        (fixtures / PRIVATE_DIRNAME).resolve()
    ):
        raise RecordRefusedError("a public case must be a fixture under evals/fixtures/")
    if not where.is_relative_to(recordings.resolve()) or where.is_relative_to(private_recordings):
        raise RecordRefusedError("a public case records under recordings/, not private/")
