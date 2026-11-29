"""Eval runner (M1 PR 7): replays recorded answers through the real pipeline and scores them.

Owner rule (docs/plans/m1.md, PR 0b): the CI `evals` job must never pass silently. Exit 0
only after a scored replay of every case: with `--fail-on-regression`, against a usable
baseline with no regression (PR 9 commits the baseline). Every failure exits non-zero with
its own code and one stderr line. Messages and the console summary never carry document
content, field values, key values or private case names. Replay opens no socket and never
builds the real provider adapter; `--live` stays unimplemented until PR 8 (Q-PR7-8).

Exit codes (also in evals/README.md), checked in this order:
    2  usage error, or --help (argparse); --write-baseline with --fail-on-regression;
       --include-private, or any private case, with --fail-on-regression or
       --write-baseline (Q-PR7-5: the baseline holds public cases only); either one
       with a --fixtures folder other than FIXTURES_DIR (`sec` M)
    10 --live: live configuration incomplete (key, models, prices, provider; names only)
    11 --live with a key: not implemented until PR 8
    20 no fixture cases found
    21 a case is invalid: incomplete (exactly one source.*, an expected.json, all resolving
       inside the fixtures root; symlinked case directories are skipped), an expected.json
       or meta.json that doesn't validate, or (during the replay) a source that doesn't parse
    22 a case has no recording folder (recordings/private/<case> for private cases), no
       usable recordings/run.json, or (during the replay) a request with no cassette
    23 --fail-on-regression and no baseline at BASELINE_PATH
    24 --fail-on-regression and the baseline is unusable (malformed, other version, other
       scoring or schema version, other fixture set)
    40 --fail-on-regression and a regression against the baseline

A scored run prints its summary on stdout and writes its report files to REPORTS_DIR.
"""

from __future__ import annotations

import argparse
import contextlib
import re
import sys
from collections.abc import Coroutine, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, NoReturn

from evals.cases import Case

if TYPE_CHECKING:
    from app.extraction.inputs import ParsedDocument
    from app.extraction.pipeline import PipelineSettings
    from evals.cases import LoadedCase
    from evals.scoring import CaseScore

_PACKAGE: Final = Path(__file__).resolve().parent
FIXTURES_DIR: Final = _PACKAGE / "fixtures"
RECORDINGS_DIR: Final = _PACKAGE / "recordings"
# ci.yml's `changes.baseline` step checks this same file (m1/engine evals exception).
BASELINE_PATH: Final = _PACKAGE / "baseline.json"
# Gitignored: report files can hold document values (public synthetic cases only).
REPORTS_DIR: Final = _PACKAGE / "reports"
PRIVATE_DIRNAME: Final = "private"

EXIT_USAGE: Final = 2
EXIT_LIVE_CONFIG: Final = 10
EXIT_LIVE_NOT_IMPLEMENTED: Final = 11
EXIT_NO_FIXTURES: Final = 20
EXIT_INVALID_FIXTURE: Final = 21
EXIT_MISSING_RECORDINGS: Final = 22
EXIT_NO_BASELINE: Final = 23
EXIT_BASELINE_UNUSABLE: Final = 24
EXIT_REGRESSION: Final = 40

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
    parser = argparse.ArgumentParser(
        prog="python -m evals.run", description="Run the extraction evals."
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
    return parser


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
    from app.extraction.spreadsheet import source_text
    from app.extraction.structured_call import ExtractionCallError
    from app.llm.fake import ReplayLLMClient
    from evals import recordings, scoring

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
        text = parsed.text if parsed.table is None else source_text(parsed.table)
        scores.append(
            scoring.score_case(
                name=case.name,
                private=case.private,
                meta=item.meta,
                expected=item.expected,
                result=result,
                input_warnings=parsed.warnings,
                source_text=text,
            )
        )
    return _Replay(scores=scores, unparsed=unparsed, missed=missed)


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

    if args.live:
        from evals import live

        try:
            live.live_config()
        except live.LiveConfigError as error:
            return _fail(EXIT_LIVE_CONFIG, f"live configuration incomplete: {error}")
        return _fail(EXIT_LIVE_NOT_IMPLEMENTED, "live mode not implemented until PR 8")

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
    regressions = () if reference is None else tuple(baselines.gate(reference, run.totals))

    from evals import report

    prompts = baselines.prompt_refs()
    info = report.RunInfo(
        created_at=created_at,
        extraction_model=run_settings.extraction.model,
        mapping_model=run_settings.mapping.model,
        prompts={p.prompt_version: p.sha256 for p in prompts},
        fixture_set_sha256=fixture_hash,
        gated=reference is not None,
        regressions=regressions,
    )
    report.write(REPORTS_DIR, run, info)
    print(report.summary(run, info), end="")

    if args.write_baseline:
        models = baselines.Models(
            extraction=run_settings.extraction.model, mapping=run_settings.mapping.model
        )
        baselines.write(
            BASELINE_PATH,
            baselines.from_run(
                run,
                fixture_set_sha256=fixture_hash,
                models=models,
                mode="replay",
                created_at=created_at,
                prompts=prompts,
            ),
        )

    if regressions:
        metrics = ", ".join(r.metric for r in regressions)
        return _fail(EXIT_REGRESSION, f"regression against the baseline: {metrics}")
    return 0


def run_cli() -> NoReturn:
    raise SystemExit(main(sys.argv[1:]))


if __name__ == "__main__":
    run_cli()
