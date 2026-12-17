"""Eval runner (M1 PR 7, PR 8): scores the real pipeline on the eval cases.

- `--replay` (CI) answers from recorded cassettes: no key, no socket, never the provider
  adapter.
- `--live` (M1 PR 8, `evals/live.py`) calls the provider through `app.llm.factory`, under a
  required cost cap (`--max-cost-usd`, at most 20) and only after `--yes`. `--record` also
  writes cassettes, only where the record guard allows and only with the pinned prompts
  (`recordings.RECORDING_PROMPTS`), then replays them and requires the same score.

Owner rule (docs/plans/m1.md, PR 0b): the CI `evals` job must never pass silently. Exit 0
only after a scored run of every selected case: a replay with `--fail-on-regression`
against a usable baseline with no regression (PR 9 commits the baseline). Every failure
exits non-zero with its own code and one stderr line. Messages and the console output never
carry document content, field values, key values or private case names.

Exit codes (also in evals/README.md), checked in this order:
    2  usage error, or --help (argparse); --write-baseline with --fail-on-regression;
       --include-private, or any private case, with --fail-on-regression or
       --write-baseline (Q-PR7-5: the baseline holds public cases only); either one
       with a --fixtures folder other than FIXTURES_DIR (`sec` M); --record,
       --max-cost-usd, --yes or --case without --live; --live with a baseline flag
       (Q-PR8-5); --live without --max-cost-usd, or one not above 0 and at most 20;
       --case with --include-private or another --fixtures folder, or naming no public
       committed case
    10 --live: live configuration incomplete (key, models, prices, provider; names only)
    20 no fixture cases found
    21 a case is invalid: incomplete (exactly one source.*, an expected.json, all resolving
       inside the fixtures root; symlinked case directories are skipped), an expected.json
       or meta.json that doesn't validate, or a source that doesn't parse
    12 --record: a loaded prompt differs from RECORDING_PROMPTS (before any request)
    13 --record: refused by the record guard (before any request, or at a write), a case's
       recording folder exists already, or recordings/run.json holds other settings
    11 --live: the plan was printed, no --yes: nothing was sent
    14 --live: the budget is reached: the next call was not sent
    15 --live: a provider error stopped the run
    16 --record: the cassettes just written don't replay to the live score
    22 (replay) a case has no recording folder (recordings/private/<case> for private
       cases), no usable recordings/run.json, recordings made with another prompt, or a
       request with no cassette
    23 --fail-on-regression and no baseline at BASELINE_PATH
    24 --fail-on-regression and the baseline is unusable (malformed, other version, other
       scoring or schema version, other fixture set)
    40 --fail-on-regression and a regression against the baseline
    41 --fail-on-regression, no regression, but the baseline is not what
       --write-baseline would write from this replay (every field but created_at,
       either direction: a stale or hand-edited baseline; OD3, M1-BASELINE-EXACT)

A live run parses every selected source before its plan, so a source that doesn't parse
stops it (21) before anything is sent. A scored run prints its summary on stdout and
writes its report files to REPORTS_DIR.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import sys
from collections.abc import Coroutine, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NoReturn

from evals.cases import Case

if TYPE_CHECKING:
    from app.extraction.extract import ExtractionResult
    from app.extraction.inputs import ParsedDocument
    from app.extraction.pipeline import PipelineSettings
    from evals.cases import LoadedCase
    from evals.live import LiveConfig
    from evals.scoring import CaseScore

_PACKAGE: Final = Path(__file__).resolve().parent
FIXTURES_DIR: Final = _PACKAGE / "fixtures"
RECORDINGS_DIR: Final = _PACKAGE / "recordings"
# Committed (M1 PR 9); CI gates every PR against it (`--fail-on-regression`).
BASELINE_PATH: Final = _PACKAGE / "baseline.json"
# Gitignored: report files can hold document values (public synthetic cases only).
REPORTS_DIR: Final = _PACKAGE / "reports"
PRIVATE_DIRNAME: Final = "private"

EXIT_USAGE: Final = 2
EXIT_LIVE_CONFIG: Final = 10
EXIT_LIVE_NOT_CONFIRMED: Final = 11
EXIT_RECORD_PROMPT: Final = 12
EXIT_RECORD_REFUSED: Final = 13
EXIT_LIVE_BUDGET: Final = 14
EXIT_LIVE_PROVIDER: Final = 15
EXIT_RECORD_REPLAY: Final = 16
EXIT_NO_FIXTURES: Final = 20
EXIT_INVALID_FIXTURE: Final = 21
EXIT_MISSING_RECORDINGS: Final = 22
EXIT_NO_BASELINE: Final = 23
EXIT_BASELINE_UNUSABLE: Final = 24
EXIT_REGRESSION: Final = 40
EXIT_BASELINE_STALE: Final = 41

# Case names are printed; anything else (spaces, customer names, control chars) is not.
_SAFE_NAME: Final = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def _fail(code: int, message: str) -> int:
    print(f"evals: {message}", file=sys.stderr)
    return code


def _names(cases: Sequence[Case], label: str) -> str:
    """Public, safe names only; private and unsafe names are counted, never shown."""
    shown = sorted(c.name for c in cases if not c.private and _SAFE_NAME.fullmatch(c.name))
    private = sum(1 for c in cases if c.private)
    unsafe = sum(1 for c in cases if not c.private and not _SAFE_NAME.fullmatch(c.name))
    parts = [", ".join(shown)] if shown else []
    if private:
        parts.append(f"{private} private")
    if unsafe:
        parts.append(f"{unsafe} with an unsafe name")
    return f"{len(cases)} {label}: " + "; ".join(parts)


def _is_private_name(name: str) -> bool:
    return name.lower() == PRIVATE_DIRNAME


def _discover(fixtures: Path, include_private: bool) -> list[Case]:
    """Cases are the non-hidden, non-symlink subdirectories; `private/` only on request.

    A case is public (its name printed, its values in the report files) only when it
    resolves inside FIXTURES_DIR and outside FIXTURES_DIR/private, and nothing on its
    path is named `private`. Every other case is private (name never printed, recording
    under recordings/private/, outcome-only reports): a `--fixtures` folder elsewhere
    may hold real POs whose folder names carry customer data (`sec` M).
    Junctions (Windows) are skipped like symlinks.
    """
    if not fixtures.is_dir():
        return []
    public_root = FIXTURES_DIR.resolve()
    private_root = (FIXTURES_DIR / PRIVATE_DIRNAME).resolve()
    path_is_private = any(_is_private_name(part) for part in fixtures.parts)

    def is_public(path: Path) -> bool:
        where = path.resolve()
        return where.is_relative_to(public_root) and not where.is_relative_to(private_root)

    def cases_in(folder: Path, private: bool) -> list[Case]:
        found = sorted(
            p
            for p in folder.iterdir()
            if p.is_dir()
            and not p.is_symlink()
            and not p.is_junction()
            and not p.name.startswith(".")
        )
        return [
            Case(p.name, p, private or path_is_private or not is_public(p))
            for p in found
            if not _is_private_name(p.name)
        ]

    cases = cases_in(fixtures, private=False)
    if include_private:
        # The private folder itself may be a symlink; its cases then fail the root check.
        for folder in sorted(p for p in fixtures.iterdir() if _is_private_name(p.name)):
            if folder.is_dir():
                cases += cases_in(folder, private=True)
    return cases


def _is_valid(case: Case, root: Path) -> bool:
    """Exactly one source.* and an expected.json, all resolving inside the fixtures root."""
    if not case.private and not _SAFE_NAME.fullmatch(case.name):
        return False
    sources = [p for p in case.path.glob("source.*") if p.is_file()]
    expected = case.path / "expected.json"
    if len(sources) != 1 or not expected.is_file():
        return False
    return all(p.resolve().is_relative_to(root) for p in (case.path, *sources, expected))


def _parser() -> argparse.ArgumentParser:
    # allow_abbrev=False (`sec` M1): a paid run or its go-ahead is asked for by the full
    # flag name only; `--liv` or `--ye` is a usage error, not `--live` or `--yes`.
    parser = argparse.ArgumentParser(
        prog="python -m evals.run", description="Run the extraction evals.", allow_abbrev=False
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true", help="score recorded answers (CI)")
    mode.add_argument("--live", action="store_true", help="call the LLM (needs LLM_API_KEY)")
    parser.add_argument("--fail-on-regression", action="store_true")
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="after a scored replay, write evals/baseline.json (reviewed in the PR diff)",
    )
    parser.add_argument("--fixtures", type=Path, default=None, metavar="DIR")
    parser.add_argument(
        "--include-private", action="store_true", help="also run fixtures/private (local only)"
    )
    live = parser.add_argument_group("live mode (--live only)")
    live.add_argument(
        "--max-cost-usd",
        default=None,
        metavar="USD",
        help="required: hard cap on the spend of the run (above 0, at most 20)",
    )
    live.add_argument(
        "--yes", action="store_true", help="go ahead after the plan (without it nothing is sent)"
    )
    live.add_argument(
        "--record",
        action="store_true",
        help="also write cassettes (synthetic committed cases, pinned prompts only)",
    )
    live.add_argument(
        "--case",
        action="append",
        default=None,
        metavar="NAME",
        help="run only this public committed case (repeatable)",
    )
    return parser


def _max_cost(value: str) -> Decimal | None:
    """The cap if it is a number above 0 and at most MAX_COST_CEILING_USD, else None."""
    from evals.live import MAX_COST_CEILING_USD

    try:
        cap = Decimal(value.strip())
    except InvalidOperation:
        return None
    if not cap.is_finite() or cap <= 0 or cap > MAX_COST_CEILING_USD:
        return None
    return cap


def _is_committed_case(name: str) -> bool:
    """A public committed case: a safe name, a real folder under FIXTURES_DIR (no link)."""
    if not _SAFE_NAME.fullmatch(name) or _is_private_name(name):
        return False
    path = FIXTURES_DIR / name
    return path.is_dir() and not path.is_symlink() and not path.is_junction()


def _live_usage(args: argparse.Namespace) -> str | None:
    """The usage error of the live flags, if any (fixed text: a name is never echoed)."""
    if not args.live:
        if args.record or args.max_cost_usd is not None or args.yes or args.case is not None:
            return "--record, --max-cost-usd, --yes and --case need --live"
        return None
    if args.fail_on_regression or args.write_baseline:
        # Q-PR8-5: the gate and the baseline come from a replay of the recordings.
        return "--live never meets the baseline (replay the recordings for it)"
    if args.max_cost_usd is None:
        return "--live needs --max-cost-usd (above 0, at most 20)"
    if _max_cost(args.max_cost_usd) is None:
        return "--max-cost-usd must be a number above 0 and at most 20"
    if args.case is not None:
        if args.include_private or (
            args.fixtures is not None and args.fixtures.resolve() != FIXTURES_DIR.resolve()
        ):
            return "--case takes public committed cases only"
        if not all(_is_committed_case(name) for name in args.case):
            return "--case names no public committed case"
    return None


def parse_source(data: bytes) -> ParsedDocument:
    """The worker's parse path: a child process with no secrets (`parse_isolated`).
    Tests may replace it with the in-process parser."""
    from app.extraction.inputs.isolate import parse_isolated

    return parse_isolated(data)


@contextlib.contextmanager
def _quiet_logs() -> Iterator[None]:
    """The pipeline's structlog lines (accounting only) would mix with the summary on
    stdout: dropped for the run, the previous configuration restored after."""
    import structlog

    def drop(*_args: object) -> NoReturn:
        raise structlog.DropEvent

    saved = structlog.get_config()
    structlog.configure(processors=[drop])
    try:
        yield
    finally:
        structlog.configure(**saved)


class SuspendedError(RuntimeError):
    """A replayed extraction tried to wait on something: replay does no I/O."""


def complete[T](coroutine: Coroutine[Any, Any, T]) -> T:
    """Run a coroutine that never suspends, with no event loop.

    Replay answers from files and the pipeline awaits nothing else, so the whole call
    completes in one step. An event loop would open a socket pair for its self-pipe; this
    keeps replay free of sockets (no socket is opened in any runner test). A coroutine that
    does suspend is a bug or an I/O attempt: it is closed and refused, never waited on.
    """
    try:
        coroutine.send(None)
    except StopIteration as done:
        result: T = done.value
        return result
    coroutine.close()
    raise SuspendedError("a replayed extraction waited on I/O")


@dataclass(frozen=True)
class _Replay:
    scores: list[CaseScore]
    unparsed: list[Case]
    missed: list[Case]


def _replay(
    loaded: Sequence[LoadedCase], recordings_dir: Path, settings: PipelineSettings
) -> _Replay:
    from app.extraction.inputs import InputError
    from app.extraction.pipeline import extract_parsed
    from app.extraction.structured_call import ExtractionCallError
    from app.llm.fake import ReplayLLMClient
    from evals import recordings

    scores: list[CaseScore] = []
    unparsed: list[Case] = []
    missed: list[Case] = []
    for item in loaded:
        case = item.case
        try:
            parsed = parse_source(item.source.read_bytes())
        except (InputError, OSError):
            unparsed.append(case)
            continue
        client = ReplayLLMClient(recordings.case_dir(recordings_dir, case))
        try:
            result = complete(extract_parsed(client, parsed, settings))
        except ExtractionCallError as error:
            if error.error.code != "llm_replay_miss":
                raise
            missed.append(case)
            continue
        scores.append(_score(item, parsed, result))
    return _Replay(scores=scores, unparsed=unparsed, missed=missed)


def _score(item: LoadedCase, parsed: ParsedDocument, result: ExtractionResult) -> CaseScore:
    from app.extraction.spreadsheet import source_text
    from evals import scoring

    text = parsed.text if parsed.table is None else source_text(parsed.table)
    return scoring.score_case(
        name=item.case.name,
        private=item.case.private,
        meta=item.meta,
        expected=item.expected,
        result=result,
        input_warnings=parsed.warnings,
        source_text=text,
    )


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit:
        # argparse exits 2 on bad usage and 0 on --help: help is never a passing run.
        return EXIT_USAGE
    if args.write_baseline and args.fail_on_regression:
        return _fail(EXIT_USAGE, "--write-baseline and --fail-on-regression exclude each other")
    if args.include_private and (args.fail_on_regression or args.write_baseline):
        return _fail(EXIT_USAGE, "--include-private never meets the baseline (public cases only)")
    if (args.fail_on_regression or args.write_baseline) and (
        args.fixtures is not None and args.fixtures.resolve() != FIXTURES_DIR.resolve()
    ):
        # The baseline is the committed fixture set: another folder never meets it.
        return _fail(EXIT_USAGE, "the baseline is only for the committed evals/fixtures")
    usage = _live_usage(args)
    if usage is not None:
        return _fail(EXIT_USAGE, usage)

    config: LiveConfig | None = None
    if args.live:
        from evals import live

        try:
            config = live.live_config()
        except live.LiveConfigError as error:
            return _fail(EXIT_LIVE_CONFIG, f"live configuration incomplete: {error}")

    fixtures: Path = args.fixtures if args.fixtures is not None else FIXTURES_DIR
    cases = _discover(fixtures, args.include_private)
    if not cases:
        return _fail(EXIT_NO_FIXTURES, "no fixtures found (expected fixtures/<case>/)")
    if (args.fail_on_regression or args.write_baseline) and any(c.private for c in cases):
        # A --fixtures path through a `private` folder makes its cases private too.
        return _fail(EXIT_USAGE, "private cases never meet the baseline (public cases only)")

    root = fixtures.resolve()
    invalid = [c for c in cases if not _is_valid(c, root)]
    if invalid:
        return _fail(
            EXIT_INVALID_FIXTURE,
            _names(invalid, "case(s) invalid or incomplete (need one source.*, expected.json)"),
        )

    from evals import cases as case_files
    from evals import recordings

    loaded: list[case_files.LoadedCase] = []
    unreadable: list[Case] = []
    for case in cases:
        try:
            loaded.append(case_files.load(case, root))
        except case_files.CaseFileError:
            unreadable.append(case)
    if unreadable:
        return _fail(
            EXIT_INVALID_FIXTURE,
            _names(unreadable, "case(s) with an invalid expected.json or meta.json"),
        )
    if config is not None:
        return _live(args, loaded, config)

    missing = [c for c in cases if not recordings.has_recording(RECORDINGS_DIR, c)]
    if missing:
        return _fail(EXIT_MISSING_RECORDINGS, _names(missing, "case(s) without a recording"))
    try:
        run_settings = recordings.read_run(RECORDINGS_DIR)
    except recordings.RecordingsError as error:
        return _fail(EXIT_MISSING_RECORDINGS, str(error))
    if run_settings is None:
        return _fail(EXIT_MISSING_RECORDINGS, "no recordings/run.json (the recording settings)")
    if run_settings.prompts != recordings.current_prompts():
        return _fail(EXIT_MISSING_RECORDINGS, "recordings were made with another prompt")

    from evals import baseline as baselines

    fixture_hash = case_files.fixture_set_sha256(loaded)
    reference: baselines.Baseline | None = None
    if args.fail_on_regression:
        if not BASELINE_PATH.is_file():
            return _fail(EXIT_NO_BASELINE, "no baseline (evals/baseline.json, committed in PR 9)")
        try:
            reference = baselines.load(BASELINE_PATH)
            baselines.check_usable(reference, fixture_hash)
        except baselines.BaselineError as error:
            return _fail(EXIT_BASELINE_UNUSABLE, str(error))

    with _quiet_logs():
        replay = _replay(loaded, RECORDINGS_DIR, run_settings.pipeline())
    if replay.unparsed:
        return _fail(
            EXIT_INVALID_FIXTURE, _names(replay.unparsed, "case(s) whose source does not parse")
        )
    if replay.missed:
        return _fail(
            EXIT_MISSING_RECORDINGS, _names(replay.missed, "case(s) with a request not recorded")
        )

    from evals import scoring

    run = scoring.aggregate(replay.scores)
    created_at = datetime.now(UTC).replace(microsecond=0)
    prompts = baselines.prompt_refs()
    # What --write-baseline writes; only with a baseline flag (public cases only, Q-PR7-5).
    replayed = (
        baselines.from_run(
            run,
            fixture_set_sha256=fixture_hash,
            models=baselines.Models(
                extraction=run_settings.extraction.model, mapping=run_settings.mapping.model
            ),
            mode="replay",
            created_at=created_at,
            prompts=prompts,
        )
        if reference is not None or args.write_baseline
        else None
    )
    regressions = () if reference is None else tuple(baselines.gate(reference, run.totals))
    differences = (
        ()
        if reference is None or replayed is None
        else tuple(baselines.differences(reference, replayed))
    )

    from evals import report

    info = report.RunInfo(
        created_at=created_at,
        extraction_model=run_settings.extraction.model,
        mapping_model=run_settings.mapping.model,
        prompts={p.prompt_version: p.sha256 for p in prompts},
        fixture_set_sha256=fixture_hash,
        gated=reference is not None,
        regressions=regressions,
        differences=differences,
    )
    report.write(REPORTS_DIR, run, info)
    print(report.summary(run, info), end="")

    if args.write_baseline and replayed is not None:
        baselines.write(BASELINE_PATH, replayed)

    if regressions:
        metrics = ", ".join(r.metric for r in regressions)
        return _fail(EXIT_REGRESSION, f"regression against the baseline: {metrics}")
    if differences:
        # Field paths and counts only (cost as its decimal, already on stdout); names and
        # hashes are named without their values.
        named = ", ".join(
            d.path if d.baseline is None else f"{d.path} {d.baseline} -> {d.current}"
            for d in differences
        )
        return _fail(
            EXIT_BASELINE_STALE,
            "baseline.json differs from the replay (no regression; re-write it with"
            f" --replay --write-baseline): {named}",
        )
    return 0


def _parse_all(
    loaded: Sequence[LoadedCase],
) -> tuple[list[tuple[LoadedCase, ParsedDocument]], list[Case]]:
    from app.extraction.inputs import InputError

    parsed: list[tuple[LoadedCase, ParsedDocument]] = []
    unparsed: list[Case] = []
    for item in loaded:
        try:
            parsed.append((item, parse_source(item.source.read_bytes())))
        except (InputError, OSError):
            unparsed.append(item.case)
    return parsed, unparsed


def _live(args: argparse.Namespace, loaded: list[LoadedCase], config: LiveConfig) -> int:
    """`--live [--record]` after the fixture checks: 12 → 13 → 21 (parse) → plan → 11 →
    the run (13, 14, 15) → score → report → 16 (D6)."""
    import asyncio

    from app.extraction.structured_call import ExtractionCallError
    from evals import cases as case_files
    from evals import live, recordings, report, scoring

    cap = _max_cost(args.max_cost_usd)
    if cap is None:  # checked with the usage errors already
        return _fail(EXIT_USAGE, "--max-cost-usd must be a number above 0 and at most 20")
    if args.case is not None:
        wanted = set(args.case)
        loaded = [item for item in loaded if not item.case.private and item.case.name in wanted]
        if not loaded:
            return _fail(EXIT_NO_FIXTURES, "no fixtures found (expected fixtures/<case>/)")
    pipeline = config.pipeline
    run_settings = recordings.RunSettings(
        recordings_version=recordings.RECORDINGS_VERSION,
        prompts=recordings.current_prompts(),
        extraction=recordings.CallSettings(
            model=pipeline.extraction.model,
            max_output_tokens=pipeline.extraction.max_output_tokens,
            effort=pipeline.extraction.effort,
        ),
        mapping=recordings.CallSettings(
            model=pipeline.mapping.model,
            max_output_tokens=pipeline.mapping.max_output_tokens,
            effort=pipeline.mapping.effort,
        ),
    )
    if args.record:
        unpinned = recordings.unpinned_prompts()
        if unpinned:
            return _fail(
                EXIT_RECORD_PROMPT, "--record needs the pinned prompts: " + "; ".join(unpinned)
            )
        try:
            refused = recordings.preflight_record(loaded, run_settings)
        except recordings.RecordRefusedError as error:
            return _fail(EXIT_RECORD_REFUSED, f"recording refused: {error}")
        if refused:
            return _fail(
                EXIT_RECORD_REFUSED,
                _names(
                    refused,
                    "case(s) refused for recording (not a synthetic committed fixture,"
                    " or the recording folder exists)",
                ),
            )

    with _quiet_logs():
        items, unparsed = _parse_all(loaded)
        if unparsed:
            return _fail(
                EXIT_INVALID_FIXTURE, _names(unparsed, "case(s) whose source does not parse")
            )
        plan = live.make_plan(
            items, pipeline, cap, record=args.record, max_retries=config.max_retries
        )
    print(live.plan_text(plan), end="", flush=True)
    if not args.yes:
        return _fail(EXIT_LIVE_NOT_CONFIRMED, "live run not confirmed: nothing was sent (--yes)")

    if args.record:
        try:
            recordings.write_run(run_settings)
        except recordings.RecordRefusedError as error:
            return _fail(EXIT_RECORD_REFUSED, f"recording refused: {error}")
    budget = live.BudgetedClient(config.client, cap, max_retries=config.max_retries)
    done: list[ExtractionResult] = []

    def progress() -> str:
        return f"{len(done)} of {len(items)} case(s) done, ${budget.spent} of ${cap} spent"

    with _quiet_logs():
        try:
            asyncio.run(live.run_cases(items, pipeline, budget, record=args.record, done=done))
        except live.BudgetExceededError:
            return _fail(
                EXIT_LIVE_BUDGET, f"live budget reached, the next call was not sent ({progress()})"
            )
        except ExtractionCallError as error:
            return _fail(
                EXIT_LIVE_PROVIDER,
                f"live provider error {error.error.code}, the run stopped ({progress()})",
            )
        except recordings.RecordRefusedError as error:
            return _fail(EXIT_RECORD_REFUSED, f"recording refused: {error} ({progress()})")
        except FileExistsError:
            return _fail(
                EXIT_RECORD_REFUSED, f"recording refused: a cassette exists already ({progress()})"
            )
        scores = [
            _score(item, parsed, result) for (item, parsed), result in zip(items, done, strict=True)
        ]

    run = scoring.aggregate(scores)
    info = report.RunInfo(
        created_at=datetime.now(UTC).replace(microsecond=0),
        extraction_model=pipeline.extraction.model,
        mapping_model=pipeline.mapping.model,
        prompts=run_settings.prompts,
        fixture_set_sha256=case_files.fixture_set_sha256(loaded),
        gated=False,
        mode="live",
        budget=(budget.spent, cap),
    )
    report.write(REPORTS_DIR, run, info)
    print(report.summary(run, info), end="")

    if args.record:
        # The cassettes just written must give the same score with no network (R5: a
        # request that differs between record and replay would make them useless).
        with _quiet_logs():
            replay = _replay(loaded, RECORDINGS_DIR, run_settings.pipeline())
        differ = len(replay.unparsed) + len(replay.missed)
        if not differ:
            differ = sum(1 for a, b in zip(replay.scores, scores, strict=True) if a != b)
        if differ:
            return _fail(
                EXIT_RECORD_REPLAY,
                f"{differ} recorded case(s) do not replay to the live score",
            )
    return 0


def run_cli() -> NoReturn:
    raise SystemExit(main(sys.argv[1:]))


if __name__ == "__main__":
    run_cli()
