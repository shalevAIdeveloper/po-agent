"""Recorded LLM answers that the runner replays (M1 PR 7, ADR 0015, owner decision Q-PR7-6).

Layout (instead of m1.md's `recordings/<prompt_version>/<model>/`: both are part of the
fingerprint already):

    recordings/run.json                          the settings the recording run used
    recordings/<case>/<fingerprint>.json         a public case's cassettes
    recordings/private/<case>/<fingerprint>.json a private case's (gitignored)

A cassette's name is `StructuredRequest.fingerprint()` (prompt version, schema hash,
model, effort, max tokens, the full system text and the content with image hashes), so a
schema retry has its own cassette, and any change to the prompt or the inputs is a miss.
`run.json` holds the prompt hashes, models, token limits and effort, never a key or
content: replay takes the settings from there, never from the environment, so CI needs no
variable, and refuses recordings made with another prompt (exit 22).

`check_recordable` is the record guard (Follow-up M1-REC, `sec` L6 of PR 2): a cassette
holds the model's output, which is document data, so only synthetic committed fixtures
may be recorded where git can see them; a private case records only under
`recordings/private/`. It runs inside the only write path (M1 PR 8, D4):
- `record_client` is the only way the runner builds a `RecordingLLMClient`; the client
  calls the guard with the exact cassette path before `mkdir` and again before an
  exclusive create;
- `write_run` always writes `run.RECORDINGS_DIR/run.json`, through `check_run_writable`;
- `preflight_record` runs the same checks for every selected case before the first
  request, so nothing is spent on a run the guard would refuse halfway.
`RECORDING_PROMPTS` pins the prompt hashes a recording may be made with (D5).

`EVAL_DOCUMENT_SALT` keys `document_id` in every eval run (record, replay, live): a
fixed constant, so a case's fingerprints are the same on every run and platform. It is
not a secret and protects nothing here (see `eval_pipeline`).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.extraction.extract import ExtractionSettings
from app.extraction.pipeline import PipelineSettings
from app.llm.client import LLMClient
from app.llm.fake import RecordingLLMClient, TooLargeError, read_capped
from app.llm.types import Effort
from evals.cases import Case
from evals.generate.meta import CaseMeta

if TYPE_CHECKING:
    from evals.cases import LoadedCase

RUN_FILE: Final = "run.json"
RECORDINGS_VERSION: Final = 1
PRIVATE_DIRNAME: Final = "private"
CASSETTE_SUFFIX: Final = ".json"
MAX_RUN_FILE_BYTES: Final = 64 * 1024
# The prompts a recording may be made with (M1 PR 8, D5): `--record` exits 12 before any
# request when a loaded prompt hashes otherwise. Pinned twice on purpose: these literals
# and `EXTRACT_PO_V2_SHA256` / `MAP_COLUMNS_V1_SHA256` in the tests must agree, so
# changing a prompt means editing both. Exactly the loaded set: extract_po/v1 stays
# in the tree (immutable) but a recording is never made with it (prompt v2 T5).
RECORDING_PROMPTS: Final[dict[str, str]] = {
    "extract_po/v2": "c0ce731f5e4214a776eaf92fa4d78501c830bfea947fd62019189d96a56e6810",
    "map_columns/v1": "febaeb06ff5b7633272473bf21ad4dd6edcc527581afa5fce897bcdb679afe46",
}
# The evals' `document_id` key (M1 PR 9b). Public on purpose: production never uses it
# (`pipeline_settings` leaves the salt unset, so every extraction draws a random one).
EVAL_DOCUMENT_SALT: Final = b"po-agent evals document_id salt v1: not a secret"
# A cassette name the preflight checks a case's folder with (no request is made yet).
_PROBE_CASSETTE: Final = "0" * 64 + CASSETTE_SUFFIX

ModelId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")]
PromptVersion = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}/v[1-9][0-9]{0,3}$")]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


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
    prompts: dict[PromptVersion, Sha256]  # prompt_version -> SHA-256 of the recording run
    extraction: CallSettings  # extract_po
    mapping: CallSettings  # map_columns

    def pipeline(self) -> PipelineSettings:
        return eval_pipeline(
            PipelineSettings(extraction=self.extraction.settings(), mapping=self.mapping.settings())
        )


def eval_pipeline(pipeline: PipelineSettings) -> PipelineSettings:
    """`pipeline` keyed with `EVAL_DOCUMENT_SALT`: what every eval run extracts with.

    A fixed salt makes the delimiter id predictable, which is what a secret salt prevents
    in production (a compromised parse child forging the closing tag, `sec` M of PR 9b).
    That is acceptable here only: the evals run synthetic, committed, public cases (and
    private cases the owner supplies), in a CLI, never in the worker.
    """
    return replace(pipeline, document_salt=EVAL_DOCUMENT_SALT)


class RecordingsError(Exception):
    """`run.json` can't be used. Fixed text only, never the file's content."""


class RecordRefusedError(Exception):
    """The record guard refused a write. Fixed text only."""


def current_prompts() -> dict[str, str]:
    """The loaded prompts' versions and SHA-256 (what a run uses now)."""
    from evals.baseline import prompt_refs

    return {ref.prompt_version: ref.sha256 for ref in prompt_refs()}


def unpinned_prompts() -> list[str]:
    """`<version> loaded <short> pinned <short>` for every prompt that differs from
    `RECORDING_PROMPTS` (versions and short hashes only)."""
    loaded = current_prompts()
    out = []
    for version in sorted(set(loaded) | set(RECORDING_PROMPTS)):
        have = loaded.get(version) or "none"
        pinned = RECORDING_PROMPTS.get(version) or "none"
        if have != pinned:
            out.append(f"{version} loaded {have[:12]} pinned {pinned[:12]}")
    return out


def case_dir(recordings: Path, case: Case) -> Path:
    """Where a case's cassettes live: `recordings/private/<case>` for a private case."""
    if case.private:
        return recordings / PRIVATE_DIRNAME / case.name
    return recordings / case.name


def linked_below(root: Path, path: Path) -> bool:
    """True if `path` isn't lexically under `root`, or if any existing part of it below
    `root` (`recordings/private`, `recordings/private/<case>`, ...) is a symlink or a
    junction: a link could steer a read or a write somewhere else (`sec` delta M)."""
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return True
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink() or current.is_junction():
            return True
    return False


def has_recording(recordings: Path, case: Case) -> bool:
    """A cheap check before parsing: the case's folder is a real directory inside the
    recordings root, reached through no symlink or junction, and holds at least one
    cassette."""
    folder = case_dir(recordings, case)
    if not folder.is_dir() or linked_below(recordings, folder):
        return False
    if not folder.resolve().is_relative_to(recordings.resolve()):
        return False
    return any(p.is_file() and p.suffix == CASSETTE_SUFFIX for p in folder.iterdir())


def read_run(recordings: Path) -> RunSettings | None:
    """None if there is no `run.json`; `RecordingsError` if it is unusable: a symlink, a
    file over `MAX_RUN_FILE_BYTES`, or not valid settings (`sec` L)."""
    path = recordings / RUN_FILE
    if not path.exists() and not path.is_symlink():
        return None
    try:
        if path.is_symlink() or not path.is_file():
            raise RecordingsError("recordings/run.json is invalid")
        return RunSettings.model_validate_json(read_capped(path, MAX_RUN_FILE_BYTES))
    except (OSError, ValidationError, TooLargeError):
        raise RecordingsError("recordings/run.json is invalid") from None


def run_text(settings: RunSettings) -> str:
    return json.dumps(settings.model_dump(mode="json"), indent=2) + "\n"


def _root_is_linked(recordings: Path) -> bool:
    return recordings.is_symlink() or recordings.is_junction()


def check_run_writable(settings: RunSettings) -> bool:
    """The guard of `run.RECORDINGS_DIR/run.json` (M1 PR 8, D4): True if it must be
    written, False if it already holds exactly these settings. Refuses
    (`RecordRefusedError`, fixed text) a linked `recordings/`, a link at `run.json`, and
    an existing `run.json` with other content."""
    from evals import run

    recordings = run.RECORDINGS_DIR
    path = recordings / RUN_FILE
    if _root_is_linked(recordings) or linked_below(recordings, path):
        raise RecordRefusedError("no symlink or junction on the way to recordings/run.json")
    if not path.exists():
        return True
    try:
        if not path.is_file():
            raise RecordRefusedError("recordings/run.json exists with other settings")
        data = read_capped(path, MAX_RUN_FILE_BYTES)
    except (OSError, TooLargeError):
        raise RecordRefusedError("recordings/run.json exists with other settings") from None
    if data != run_text(settings).encode("utf-8"):
        raise RecordRefusedError("recordings/run.json exists with other settings")
    return False


def write_run(settings: RunSettings) -> None:
    """Write `run.RECORDINGS_DIR/run.json`: guard, `mkdir`, guard, exclusive create. An
    existing file with exactly these bytes is left as it is."""
    from evals import run

    if not check_run_writable(settings):
        return
    run.RECORDINGS_DIR.mkdir(parents=True, exist_ok=True)
    if not check_run_writable(settings):
        return
    with (run.RECORDINGS_DIR / RUN_FILE).open("x", encoding="utf-8", newline="\n") as file:
        file.write(run_text(settings))


def record_client(case: Case, meta: CaseMeta | None, inner: LLMClient) -> RecordingLLMClient:
    """The only `RecordingLLMClient` the runner builds: it writes into the case's own
    folder under `run.RECORDINGS_DIR`, and `check_recordable` runs before every write."""
    from evals import run

    return RecordingLLMClient(
        inner,
        case_dir(run.RECORDINGS_DIR, case),
        before_write=partial(check_recordable, case, meta),
    )


def preflight_record(loaded: Sequence[LoadedCase], settings: RunSettings) -> list[Case]:
    """Before the first request of `--record`: the cases the guard would refuse, or whose
    recording folder exists already (resume: delete it and use `--case`). Raises
    `RecordRefusedError` if `run.json` is linked or exists with other settings."""
    from evals import run

    refused = []
    for item in loaded:
        folder = case_dir(run.RECORDINGS_DIR, item.case)
        if folder.exists() or folder.is_symlink() or folder.is_junction():
            refused.append(item.case)
            continue
        try:
            check_recordable(item.case, item.meta, folder / _PROBE_CASSETTE)
        except RecordRefusedError:
            refused.append(item.case)
    check_run_writable(settings)
    return refused


def check_recordable(case: Case, meta: CaseMeta | None, cassette: Path) -> None:
    """Refuse a cassette write that could put document data where git sees it.

    Bound to the runner's own roots (`run.FIXTURES_DIR`, `run.RECORDINGS_DIR`), never to
    paths a caller passes in (`sec` L), and `cassette` must sit directly in the case's
    own folder (`case_dir`):
    - a private case writes only under `recordings/private/<case>/`;
    - a public case needs a `meta.json` with `synthetic: true`, must sit under the
      committed `fixtures/` root but outside `fixtures/private/`, and writes under
      `recordings/<case>/`.
    `record_client` makes `RecordingLLMClient` call this before every cassette write.
    """
    from evals import run

    recordings, fixtures = run.RECORDINGS_DIR, run.FIXTURES_DIR
    if _root_is_linked(recordings):
        raise RecordRefusedError("no symlink or junction on the way to a recording")
    folder = case_dir(recordings, case)
    where = cassette.resolve()
    if where.parent != folder.resolve():
        raise RecordRefusedError("a cassette goes directly into its own case folder")
    # A linked `recordings/private` or `recordings/private/<case>` (or the cassette
    # itself) would steer a private answer into a folder git sees (`sec` delta M).
    if linked_below(recordings, folder) or cassette.is_symlink():
        raise RecordRefusedError("no symlink or junction on the way to a recording")
    private_root = (recordings / PRIVATE_DIRNAME).resolve()
    if case.private:
        if not where.is_relative_to(private_root):
            raise RecordRefusedError("a private case records only under recordings/private/")
        return
    if not where.is_relative_to(recordings.resolve()) or where.is_relative_to(private_root):
        raise RecordRefusedError("a public case records under recordings/, not private/")
    if meta is None or meta.synthetic is not True:
        raise RecordRefusedError("a public case needs a meta.json with synthetic: true")
    path = case.path.resolve()
    if not path.is_relative_to(fixtures.resolve()) or path.is_relative_to(
        (fixtures / PRIVATE_DIRNAME).resolve()
    ):
        raise RecordRefusedError("a public case must be a fixture under evals/fixtures/")
