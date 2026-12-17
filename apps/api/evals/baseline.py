"""The eval baseline (`baseline.v1`) and the regression gate (M1 PR 7, ADR 0015).

The file (`evals/baseline.json`) was committed by PR 9, which also ended the `m1/engine`
evals exception in CI; PR 7 defined and tested the format only.

It holds counts (integer numerators and denominators), never rates, field values or
case names, and only public cases (`--include-private` can't be combined with a
baseline, owner decision Q-PR7-5).

Gate (`--fail-on-regression`, owner decisions Q8 and Q-PR7-2), against a usable baseline
(same `baseline_version`, `scoring_version`, `schema_version` and fixture set):
- header accuracy, line field accuracy, the gated line F1 (known-gap lines left out) and
  `document_type` accuracy fail when they drop by more than 0.5 percentage points;
- the invented count and the non-known-gap extra line count fail on any rise.
Known-gap lines, per-tag numbers, warnings, grounding and cost are reported only.

Exact baseline (OD3, M1-BASELINE-EXACT): after the gate, `differences()` compares the
committed baseline with what `--write-baseline` would write from the same replay, every
field but `created_at`; any difference, in either direction, fails the run (exit 41).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Any, Final, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.extraction.column_mapping import PROMPT_NAME as MAP_PROMPT
from app.extraction.column_mapping import PROMPT_VERSION as MAP_VERSION
from app.extraction.extract import PROMPT_NAME as EXTRACT_PROMPT
from app.extraction.extract import PROMPT_VERSION as EXTRACT_VERSION
from app.extraction.schema import SCHEMA_VERSION
from app.llm.fake import TooLargeError, read_capped
from app.llm.prompts import load_prompt
from evals.scoring import SCORING_VERSION, Counts, RunScore

BASELINE_VERSION: Final = "eval_baseline.v1"
# A headline metric may drop by at most this much (0.5 percentage points).
TOLERANCE: Final = Fraction(5, 1000)
# A real baseline is about 2 KB; checked before the file is read (`sec` L).
MAX_BASELINE_BYTES: Final = 5 * 1024 * 1024

NonNegative = Annotated[int, Field(ge=0, strict=True)]
Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
ModelId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")]


def _utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0):
        raise ValueError("must be a UTC time")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Ratio(_Model):
    numerator: NonNegative
    denominator: NonNegative

    @model_validator(mode="after")
    def _at_most_one(self) -> Self:
        if self.numerator > self.denominator:
            raise ValueError("numerator above denominator")
        return self

    @property
    def value(self) -> Fraction | None:
        return None if self.denominator == 0 else Fraction(self.numerator, self.denominator)


class LineCounts(_Model):
    expected: NonNegative
    matched: NonNegative
    extra: NonNegative  # unmatched predicted lines that are not a known gap (gated)
    known_gap: NonNegative  # reported only

    @property
    def f1(self) -> Fraction | None:
        """The gated F1: known-gap lines left out."""
        denominator = self.expected + self.matched + self.extra
        return None if denominator == 0 else Fraction(2 * self.matched, denominator)


class PromptRef(_Model):
    prompt_version: Annotated[str, Field(pattern=r"^[a-z_]+/v[0-9]+$")]
    sha256: Sha256


class Models(_Model):
    extraction: ModelId
    mapping: ModelId


class Baseline(_Model):
    baseline_version: Literal["eval_baseline.v1"]
    scoring_version: str
    schema_version: str
    prompts: list[PromptRef]
    models: Models
    fixture_set_sha256: Sha256
    case_count: Annotated[int, Field(ge=1, strict=True)]
    created_at: Annotated[datetime, AfterValidator(_utc)]
    mode: Literal["replay", "live"]
    header_accuracy: Ratio
    line_field_accuracy: Ratio
    document_type_accuracy: Ratio
    lines: LineCounts
    invented: Ratio  # invented / scored fields with a null truth
    correct_null: Ratio
    failed_cases: NonNegative
    calls: NonNegative
    latency_ms: NonNegative
    cost_usd: Annotated[str, Field(pattern=r"^[0-9]+(\.[0-9]+)?$")]


class BaselineError(Exception):
    """Why a baseline can't be used. The message is fixed text, never file content."""


def prompt_refs() -> list[PromptRef]:
    refs = []
    for name, version in ((EXTRACT_PROMPT, EXTRACT_VERSION), (MAP_PROMPT, MAP_VERSION)):
        prompt = load_prompt(name, version)
        refs.append(PromptRef(prompt_version=prompt.prompt_version, sha256=prompt.sha256))
    return refs


def from_run(
    run: RunScore,
    *,
    fixture_set_sha256: str,
    models: Models,
    mode: Literal["replay", "live"],
    created_at: datetime,
    prompts: list[PromptRef] | None = None,
) -> Baseline:
    if any(case.private for case in run.cases):
        raise ValueError("a baseline holds public cases only")
    t = run.totals
    return Baseline(
        baseline_version=BASELINE_VERSION,
        scoring_version=SCORING_VERSION,
        schema_version=SCHEMA_VERSION,
        prompts=prompt_refs() if prompts is None else prompts,
        models=models,
        fixture_set_sha256=fixture_set_sha256,
        case_count=t.cases,
        created_at=created_at,
        mode=mode,
        header_accuracy=Ratio(numerator=t.header_correct, denominator=t.header_scored),
        line_field_accuracy=Ratio(numerator=t.line_correct, denominator=t.line_scored),
        document_type_accuracy=Ratio(
            numerator=t.document_type_correct, denominator=t.document_type_scored
        ),
        lines=LineCounts(
            expected=t.lines_expected,
            matched=t.lines_matched,
            extra=t.lines_extra,
            known_gap=t.lines_known_gap,
        ),
        invented=Ratio(numerator=t.invented, denominator=t.null_truth),
        correct_null=Ratio(numerator=t.correct_null, denominator=t.null_truth),
        failed_cases=t.failed,
        calls=t.calls,
        latency_ms=t.latency_ms,
        cost_usd=format(t.cost_usd, "f"),
    )


def dump(baseline: Baseline) -> str:
    return json.dumps(baseline.model_dump(mode="json"), indent=2) + "\n"


def write(path: Path, baseline: Baseline) -> None:
    path.write_text(dump(baseline), encoding="utf-8", newline="\n")


def load(path: Path) -> Baseline:
    try:
        # One read, capped (`sec` delta L): no size check a writer could outrun.
        raw = read_capped(path, MAX_BASELINE_BYTES)
    except TooLargeError:
        raise BaselineError("baseline is too large") from None
    except OSError:
        raise BaselineError("baseline is not readable JSON") from None
    try:
        data: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise BaselineError("baseline is not readable JSON") from None
    if not isinstance(data, dict):
        raise BaselineError("baseline is malformed")
    if data.get("baseline_version") != BASELINE_VERSION:
        raise BaselineError(f"baseline is not {BASELINE_VERSION}")
    try:
        return Baseline.model_validate(data)
    except ValidationError:
        # The error text can quote the file: never shown.
        raise BaselineError("baseline is malformed") from None


def check_usable(baseline: Baseline, fixture_set_sha256: str) -> None:
    if baseline.scoring_version != SCORING_VERSION:
        raise BaselineError(
            f"baseline was scored with another scoring_version ({SCORING_VERSION} now)"
        )
    if baseline.schema_version != SCHEMA_VERSION:
        raise BaselineError(f"baseline is for another schema_version ({SCHEMA_VERSION} now)")
    if baseline.fixture_set_sha256 != fixture_set_sha256:
        raise BaselineError("baseline is for another fixture set")


@dataclass(frozen=True, slots=True)
class Regression:
    metric: str
    baseline: Fraction | int
    current: Fraction | int


def _headline(counts: Counts) -> dict[str, Fraction | None]:
    return {
        "header_accuracy": counts.header_accuracy,
        "line_field_accuracy": counts.line_field_accuracy,
        "line_f1": counts.line_f1(),
        "document_type_accuracy": counts.document_type_accuracy,
    }


def _baseline_headline(baseline: Baseline) -> dict[str, Fraction | None]:
    return {
        "header_accuracy": baseline.header_accuracy.value,
        "line_field_accuracy": baseline.line_field_accuracy.value,
        "line_f1": baseline.lines.f1,
        "document_type_accuracy": baseline.document_type_accuracy.value,
    }


def gate(baseline: Baseline, current: Counts) -> list[Regression]:
    """Every regression; empty means the run passes."""
    found: list[Regression] = []
    now = _headline(current)
    for metric, before in _baseline_headline(baseline).items():
        after = now[metric]
        if before is not None and after is not None and after < before - TOLERANCE:
            found.append(Regression(metric, before, after))
    if current.invented > baseline.invented.numerator:
        found.append(Regression("invented", baseline.invented.numerator, current.invented))
    if current.lines_extra > baseline.lines.extra:
        found.append(Regression("extra_lines", baseline.lines.extra, current.lines_extra))
    return found


def cost(baseline: Baseline) -> Decimal:
    return Decimal(baseline.cost_usd)


# OD3 (M1-BASELINE-EXACT): the committed baseline must be what --write-baseline would write
# from the same replay. Every field is compared except these, so a field added later is
# compared by default.
NOT_COMPARED: Final = frozenset({"created_at"})
# Compared as decimal numbers ("1.7387030" equals "1.738703") and shown as written.
_DECIMALS: Final = frozenset({"cost_usd"})


@dataclass(frozen=True, slots=True)
class Difference:
    """One field where the committed baseline and the replay differ.

    `baseline` / `current` are counts for integer fields, decimal strings for cost, and
    None for names and hashes (prompts, models, mode, versions): those are named only.
    """

    path: str  # dotted, e.g. "invented.numerator"
    baseline: int | str | None
    current: int | str | None


def differences(committed: Baseline, replayed: Baseline) -> list[Difference]:
    """Every field (but `created_at`) where `committed` differs from `replayed`, in file order."""
    found: list[Difference] = []
    _compare(
        "",
        committed.model_dump(mode="json", exclude=set(NOT_COMPARED)),
        replayed.model_dump(mode="json", exclude=set(NOT_COMPARED)),
        found,
    )
    return found


def _compare(path: str, before: object, after: object, found: list[Difference]) -> None:
    if isinstance(before, dict) and isinstance(after, dict):
        for key in before:  # both dumps of one model: the same keys, in file order
            child = key if not path else f"{path}.{key}"
            _compare(child, before.get(key), after.get(key), found)
        return
    if path in _DECIMALS and isinstance(before, str) and isinstance(after, str):
        if Decimal(before) != Decimal(after):
            found.append(Difference(path, before, after))
        return
    if before == after and type(before) is type(after):
        return
    if type(before) is int and type(after) is int:
        found.append(Difference(path, before, after))
    else:
        found.append(Difference(path, None, None))
