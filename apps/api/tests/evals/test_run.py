"""The eval runner: a scored run, and every other outcome fails with its own exit code.

Owner rule (M1 PR 0b): never pass silently. Since PR 7 a run exits 0 only after a scored
replay of every case (and, with --fail-on-regression, a usable baseline and no
regression), or (PR 8) a scored live run that was confirmed, stayed in budget and, with
--record, replays to the same score. Since PR 9 the committed fixtures have recordings and
a baseline, so CI's command exits 0 (and 40 on a regression). Live arms use an injected
client (never the provider adapter); `tests/evals/test_live.py` drives the real adapter
over a mock transport.
"""

import itertools
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from app.extraction import extract
from app.extraction.inputs import ParsedDocument, parse_document, run_parsers
from app.llm.client import build_result
from app.llm.errors import LLMError
from app.llm.types import LLMResult, StructuredRequest
from evals import recordings, run
from tests.evals.replay_support import (
    RUN_SETTINGS,
    allow_any_write,
    record,
    write_run_file,
)

# The extract_po version the runner loads ("extract_po/v2" since prompt v2 T5).
EXTRACT_PROMPT = f"extract_po/v{extract.PROMPT_VERSION}"
EXTRACT_STEM = EXTRACT_PROMPT.replace("/", "-")

# Kept before the autouse fixture replaces it: a live run needs an event loop, whose
# self-pipe on Windows is a localhost socket pair (plan "Live-test guard").
_REAL_SOCKET = socket.socket
_EXTRACTION_MODEL = "claude-sonnet-5-5"
_MAPPING_MODEL = "claude-haiku-5-5"

_API_DIR = Path(__file__).resolve().parents[2]
_REPO_ROOT = _API_DIR.parents[1]

# Planted in fixture files: no message may ever echo document content.
_DOC_MARKER = "DOC-CONTENT-MARKER-7f3a"
_KEY_VALUE = "sk-test-not-a-real-key-91c2"

_EXIT_CODES = {
    name: value
    for name, value in vars(run).items()
    if name.startswith("EXIT_") and isinstance(value, int)
}

# Every tmp case has these same bytes, so one recording fits any case folder.
_LINE = "1 AB-1 Widget 2 EA 5.00 10.00"
_SOURCE = (
    "From: buyer@example.com\r\n"
    "To: orders@example.com\r\n"
    "Subject: Order 4500\r\n"
    "Date: Mon, 02 Nov 2026 09:30:00 +0000\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "\r\n"
    f"Order 4500\r\nNotes: {_DOC_MARKER}\r\n{_LINE}\r\n"
).encode()


def _truth(**header: Any) -> dict[str, Any]:
    return {
        "schema_version": "po_extraction.v1",
        "document_type": "purchase_order",
        "header": {
            "customer_name": None,
            "customer_po_number": "4500",
            "po_date_raw": None,
            "po_date": None,
            "requested_ship_date_raw": None,
            "requested_ship_date": None,
            "ship_to": None,
            "bill_to": None,
            "order_total": None,
            "currency": None,
            "payment_terms": None,
            "notes": _DOC_MARKER,
            **header,
        },
        "header_confidence": 1.0,
        "lines": [
            {
                "raw_text": _LINE,
                "line_no": 1,
                "line_type": "product",
                "customer_part_number": "AB-1",
                "vendor_part_number": None,
                "description": "Widget",
                "qty": "2",
                "uom": "EA",
                "unit_price": "5.00",
                "price_per": None,
                "extended_price": "10.00",
                "page": None,
                "confidence": 1.0,
            }
        ],
    }


_META: dict[str, Any] = {
    "synthetic": True,
    "schema_version": "eval_case_meta.v1",
    "generator": "evals.generate",
    "generator_version": 1,
    "seed": 1,
    "input_type": "eml",
    "group": "eml",
    "tags": ["eml"],
    "pages": 1,
    "sender_email": "buyer@example.com",
    "received_at": "2026-11-02T09:30:00Z",
    "expected_input_warnings": [],
    "expected_extraction_warnings": [],
    "not_scored": [],
    "not_scored_reasons": {},
    "known_gap": [],
    "known_gap_raw_texts": [],
}


# These read the committed evals/fixtures (FIXTURES_DIR stays the package's for them).
_COMMITTED_FIXTURE_TESTS = frozenset(
    {
        "test_fixtures_dir_is_the_packages_fixtures",
        "test_the_committed_fixtures_have_cases_and_recordings",
    }
)


@pytest.fixture(autouse=True)
def _isolated(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, request: pytest.FixtureRequest
) -> None:
    """No real key, no network, and recordings/baseline in tmp (never the repo's).

    `tmp_path / "fixtures"` stands in for the committed fixtures root: only a case under
    FIXTURES_DIR is public (`sec` M), so the tests' public cases live there."""
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    if request.function.__name__ not in _COMMITTED_FIXTURE_TESTS:
        monkeypatch.setattr(run, "FIXTURES_DIR", tmp_path / "fixtures")
    monkeypatch.setattr(run, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(run, "BASELINE_PATH", tmp_path / "baseline.json")
    monkeypatch.setattr(run, "REPORTS_DIR", tmp_path / "reports")
    # In-process parsing keeps these tests fast; test_replay_e2e runs the child process.
    monkeypatch.setattr(run, "parse_source", parse_document)

    def _no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the eval runner must not open sockets")

    monkeypatch.setattr(socket, "socket", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)

    def _no_adapter(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("replay must never build the real provider adapter")

    from app.llm import factory
    from app.llm.providers import anthropic

    monkeypatch.setattr(anthropic.AnthropicLLMClient, "__init__", _no_adapter)
    monkeypatch.setattr(factory, "create_llm_client", _no_adapter)
    # Live mode reads Settings(): never the developer's .env files in a test.
    from app.config import Settings
    from evals import live

    monkeypatch.setattr(live, "load_settings", lambda: Settings(_env_file=None))


def _case(
    root: Path,
    name: str,
    *,
    source: bool = True,
    expected: bool = True,
    meta: bool = True,
    truth: dict[str, Any] | None = None,
) -> Path:
    """A valid case (an email PO) unless a part is left out."""
    case = root / name
    case.mkdir(parents=True)
    if source:
        (case / "source.eml").write_bytes(_SOURCE)
    if expected:
        (case / "expected.json").write_text(json.dumps(truth or _truth()), encoding="utf-8")
    if expected and meta:
        (case / "meta.json").write_text(json.dumps(_META), encoding="utf-8")
    return case


def _parsed() -> ParsedDocument:
    outcome = run_parsers(_SOURCE)
    assert isinstance(outcome, ParsedDocument)
    return outcome


def _record(name: str, *, private: bool = False, answer: dict[str, Any] | None = None) -> None:
    """Cassettes for case `name` (the model answers `answer`, default the truth), plus
    recordings/run.json."""
    folder = run.RECORDINGS_DIR / "private" / name if private else run.RECORDINGS_DIR / name
    record(_parsed(), [json.dumps(answer or _truth())], folder)
    recordings.write_run(RUN_SETTINGS)


def _symlink(link: Path, target: Path, *, is_dir: bool) -> None:
    """Skips only where the OS refuses symlinks (Windows without the privilege)."""
    try:
        link.symlink_to(target, target_is_directory=is_dir)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"this Windows account cannot create symlinks ({exc.winerror})")
        raise


def _baseline() -> None:
    run.BASELINE_PATH.write_text("{}", encoding="utf-8")


def _write_baseline(capsys: pytest.CaptureFixture[str], fixtures: Path) -> None:
    code, _, err = _run(capsys, "--replay", "--write-baseline", "--fixtures", str(fixtures))
    assert (code, err) == (0, ""), err
    assert run.BASELINE_PATH.is_file()


def _main(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str]:
    code = run.main(list(argv))
    out, err = capsys.readouterr()
    assert out == "", "the runner writes only to stderr"
    return code, err


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    """Like _main, for runs that may score (and print a summary on stdout)."""
    code = run.main(list(argv))
    out, err = capsys.readouterr()
    assert _DOC_MARKER not in out
    return code, out, err


def _assert_one_line(err: str) -> None:
    assert err.endswith("\n")
    assert err.count("\n") == 1, err
    assert _DOC_MARKER not in err
    assert _KEY_VALUE not in err


# --- constants -----------------------------------------------------------------------------


def test_fixtures_dir_is_the_packages_fixtures() -> None:
    assert Path(run.__file__).resolve().parent / "fixtures" == run.FIXTURES_DIR


def test_module_paths_point_into_the_evals_package() -> None:
    # RECORDINGS_DIR/BASELINE_PATH are patched per test (autouse), so check the source.
    package = Path(run.__file__).resolve().parent
    source = (package / "run.py").read_text(encoding="utf-8")
    assert 'FIXTURES_DIR: Final = _PACKAGE / "fixtures"' in source
    assert 'RECORDINGS_DIR: Final = _PACKAGE / "recordings"' in source
    # The committed baseline (PR 9) is this exact file.
    assert 'BASELINE_PATH: Final = _PACKAGE / "baseline.json"' in source
    assert package == Path(__file__).resolve().parents[2] / "evals"


def test_exit_codes_are_distinct_and_never_zero() -> None:
    assert set(_EXIT_CODES) == {
        "EXIT_USAGE",
        "EXIT_LIVE_CONFIG",
        "EXIT_LIVE_NOT_CONFIRMED",
        "EXIT_RECORD_PROMPT",
        "EXIT_RECORD_REFUSED",
        "EXIT_LIVE_BUDGET",
        "EXIT_LIVE_PROVIDER",
        "EXIT_RECORD_REPLAY",
        "EXIT_NO_FIXTURES",
        "EXIT_INVALID_FIXTURE",
        "EXIT_MISSING_RECORDINGS",
        "EXIT_NO_BASELINE",
        "EXIT_BASELINE_UNUSABLE",
        "EXIT_REGRESSION",
        "EXIT_BASELINE_STALE",
    }
    assert 0 not in _EXIT_CODES.values()
    assert len(set(_EXIT_CODES.values())) == len(_EXIT_CODES)
    assert (run.EXIT_BASELINE_UNUSABLE, run.EXIT_REGRESSION, run.EXIT_BASELINE_STALE) == (
        24,
        40,
        41,
    )
    assert set(_EXIT_CODES.values()) == {2, 10, 11, 12, 13, 14, 15, 16, 20, 21, 22, 23, 24, 40, 41}


# --- arguments -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--fail-on-regression"],
        ["--replay", "--live"],
        ["--replay", "--unknown"],
        ["--help"],
        ["-h"],
        ["--replay", "--help"],
    ],
)
def test_usage_errors_and_help_exit_with_the_usage_code(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    code = run.main(argv)
    capsys.readouterr()

    assert code == run.EXIT_USAGE


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["--write-baseline", "--fail-on-regression"], "exclude each other"),
        (["--include-private", "--fail-on-regression"], "public cases only"),
        (["--include-private", "--write-baseline"], "public cases only"),
    ],
)
def test_flags_that_contradict_the_baseline_are_usage_errors(
    argv: list[str], message: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Checked before anything else: even with valid, recorded fixtures.
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")

    code, err = _main(capsys, "--replay", *argv, "--fixtures", str(fixtures))

    assert code == run.EXIT_USAGE
    assert message in err
    _assert_one_line(err)
    assert not run.BASELINE_PATH.exists()


@pytest.mark.parametrize("flag", ["--write-baseline", "--fail-on-regression"])
def test_cases_private_by_their_path_never_meet_the_baseline(
    flag: str,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Even the fixtures root itself: a path through a `private` folder makes its cases
    # private, and they never meet the baseline.
    fixtures = tmp_path / "private" / "fixtures"
    monkeypatch.setattr(run, "FIXTURES_DIR", fixtures)
    _case(fixtures, "customer_po")
    _record("customer_po", private=True)

    code, err = _main(capsys, "--replay", flag, "--fixtures", str(fixtures))

    assert code == run.EXIT_USAGE
    assert err == "evals: private cases never meet the baseline (public cases only)\n"
    assert not run.BASELINE_PATH.exists()


@pytest.mark.parametrize("flag", ["--write-baseline", "--fail-on-regression"])
def test_the_baseline_flags_need_the_committed_fixtures_root(
    flag: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # sec M / dev Info: the baseline is the committed fixture set, never another folder.
    elsewhere = tmp_path / "elsewhere"
    _case(elsewhere, "clean_pdf")
    _record("clean_pdf", private=True)

    code, err = _main(capsys, "--replay", flag, "--fixtures", str(elsewhere))

    assert code == run.EXIT_USAGE
    assert err == "evals: the baseline is only for the committed evals/fixtures\n"
    assert not run.BASELINE_PATH.exists()
    # The same root as FIXTURES_DIR, spelled differently, is fine.
    _case(run.FIXTURES_DIR, "clean_pdf")
    _record("clean_pdf")
    same = run.FIXTURES_DIR / "." / "clean_pdf" / ".."
    code, _, err = _run(capsys, "--replay", "--write-baseline", "--fixtures", str(same))
    assert (code, err) == (0, "")


def test_a_case_outside_the_committed_fixtures_is_private(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # sec M: a --fixtures folder elsewhere may hold real POs named after their customer.
    outside = tmp_path / "downloads"
    _case(outside, "acme_po_4411")

    code, err = _main(capsys, "--replay", "--fixtures", str(outside))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: 1 case(s) without a recording: 1 private\n"

    _record("acme_po_4411", private=True)
    code, out, err = _run(capsys, "--replay", "--fixtures", str(outside))

    assert (code, err) == (0, "")
    assert "acme_po_4411" not in out
    (report_file,) = run.REPORTS_DIR.glob("*.json")
    text = report_file.read_text(encoding="utf-8")
    assert "acme_po_4411" not in text
    assert _DOC_MARKER not in text  # outcome-only: no value reaches the report
    assert json.loads(text)["cases"][0]["case"] == "private-1"


# --- live mode (M1 PR 8) ------------------------------------------------------------------


class _Answers:
    """Answers every request with the truth of the tmp email case (plus one invented
    payment term), or raises `error`. Counts what reached it."""

    provider = "fake"

    def __init__(self, error: LLMError | None = None) -> None:
        self.error = error
        self.requests = 0

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        self.requests += 1
        if self.error is not None:
            raise self.error
        return build_result(
            request,
            provider=self.provider,
            model=request.model,
            raw_output=json.dumps(_truth(payment_terms="Net 30")),
            stop_reason="end_turn",
            provider_request_id=None,
            latency_ms=0,
            input_tokens=10,
            output_tokens=10,
        )


def _live_env(monkeypatch: pytest.MonkeyPatch, client: Any, key: str | None = _KEY_VALUE) -> None:
    from app.llm import factory

    if key is None:
        monkeypatch.delenv("LLM_API_KEY", raising=False)
    else:
        monkeypatch.setenv("LLM_API_KEY", key)
    monkeypatch.setenv("LLM_EXTRACTION_MODEL", _EXTRACTION_MODEL)
    monkeypatch.setenv("LLM_MAPPING_MODEL", _MAPPING_MODEL)
    monkeypatch.setattr(factory, "create_llm_client", lambda _settings: client)


def _no_network(*_args: object, **_kwargs: object) -> None:
    raise AssertionError("the eval runner must not open a network connection")


def _event_loop_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The loop's own socket pair only: name resolution and connections stay blocked."""
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET)
    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)


_LIVE = ("--live", "--max-cost-usd", "5")


@pytest.mark.parametrize("value", [None, "", "   "])
def test_live_without_a_key_fails(
    value: str | None, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if value is not None:
        monkeypatch.setenv("LLM_API_KEY", value)

    code, err = _main(capsys, *_LIVE)

    assert code == run.EXIT_LIVE_CONFIG
    assert "LLM_API_KEY" in err
    _assert_one_line(err)


def test_live_without_yes_prints_the_plan_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    client = _Answers()
    _live_env(monkeypatch, client)
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    before = set(sys.modules)

    code, out, err = _run(capsys, *_LIVE, "--fixtures", str(fixtures))

    assert code == run.EXIT_LIVE_NOT_CONFIRMED
    assert err == "evals: live run not confirmed: nothing was sent (--yes)\n"
    assert out.startswith("evals: live plan: 1 case(s) (eml 1), 0 private\n")
    assert client.requests == 0
    imported = set(sys.modules) - before
    assert not {m for m in imported if m.split(".")[0] in {"anthropic", "openai", "httpx"}}


def test_live_checks_come_before_fixture_checks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # No fixtures at all, but the missing key is reported first.
    code, _ = _main(capsys, *_LIVE, "--fixtures", str(tmp_path / "absent"))

    assert code == run.EXIT_LIVE_CONFIG


def test_a_live_run_without_record_scores_and_leaves_the_recordings_absent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _event_loop_sockets(monkeypatch)
    client = _Answers()
    _live_env(monkeypatch, client)
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "a_case")
    _case(fixtures, "b_case")

    code, out, err = _run(capsys, *_LIVE, "--yes", "--fixtures", str(fixtures))

    assert (code, err) == (0, "")
    assert client.requests == 2
    assert "evals: 2 case(s) scored (0 private), 0 failed extraction(s)\n" in out
    assert not run.RECORDINGS_DIR.exists()
    assert not run.BASELINE_PATH.exists()
    assert len(list(run.REPORTS_DIR.glob(f"*-live-{EXTRACT_STEM}-claude-sonnet-5-5.json"))) == 1


@pytest.mark.parametrize("record", [False, True])
def test_a_provider_error_stops_the_live_run(
    record: bool,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _event_loop_sockets(monkeypatch)
    client = _Answers(error=LLMError("llm_auth", status_code=401))
    _live_env(monkeypatch, client)
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "a_case")
    _case(fixtures, "b_case")

    argv = [*_LIVE, "--yes", "--fixtures", str(fixtures)] + (["--record"] if record else [])
    code, out, err = _run(capsys, *argv)

    assert code == run.EXIT_LIVE_PROVIDER
    # The failed call counts at its reserve (it may have been billed).
    assert err.startswith(
        "evals: live provider error llm_auth, the run stopped (0 of 2 case(s) done, $0."
    )
    assert err.endswith(" of $5 spent)\n")
    assert client.requests == 1  # the run stopped: b_case was never sent
    assert "scored" not in out
    assert not run.REPORTS_DIR.exists()
    # --record had written run.json only: the failed call left no cassette.
    assert not (run.RECORDINGS_DIR / "a_case").exists()


def test_case_selects_public_committed_cases_in_both_spellings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _event_loop_sockets(monkeypatch)
    client = _Answers()
    _live_env(monkeypatch, client)
    for name in ("a_case", "b_case", "c_case"):
        _case(run.FIXTURES_DIR, name)

    # evals-live.yml passes `--case=NAME`, one argument each.
    code, out, err = _run(capsys, *_LIVE, "--yes", "--case=c_case", "--case", "a_case")

    assert (code, err) == (0, "")
    assert client.requests == 2
    assert out.startswith("evals: live plan: 2 case(s) (eml 2), 0 private\n")


@pytest.mark.parametrize(
    "extra",
    [
        ["--case", "Acme Customer"],
        ["--case", "absent_case"],
        ["--case=private"],
        ["--case", "a_case", "--include-private"],
        ["--case", "a_case", "--fixtures", "elsewhere"],
    ],
)
def test_case_never_names_anything_but_a_public_committed_case(
    extra: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = _Answers()
    _live_env(monkeypatch, client)
    _case(run.FIXTURES_DIR, "a_case")
    _case(run.FIXTURES_DIR / "private", "acme_po")

    code, err = _main(capsys, *_LIVE, "--yes", *extra)

    assert code == run.EXIT_USAGE
    assert err in (
        "evals: --case names no public committed case\n",
        "evals: --case takes public committed cases only\n",
    )
    assert "Acme" not in err and "absent_case" not in err
    assert client.requests == 0


# --- replay mode: what must be present -----------------------------------------------------


def test_no_fixtures_dir_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    code, err = _main(capsys, "--replay", "--fixtures", str(tmp_path / "absent"))

    assert code == run.EXIT_NO_FIXTURES
    assert "no fixtures" in err
    _assert_one_line(err)


def test_empty_fixtures_dir_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / ".gitkeep").write_text("", encoding="utf-8")
    (fixtures / ".hidden").mkdir()

    code, err = _main(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_NO_FIXTURES
    _assert_one_line(err)


def _committed_cases() -> list[str]:
    return sorted(
        p.name
        for p in run.FIXTURES_DIR.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name != "private"
    )


def test_the_committed_fixtures_have_cases_and_recordings() -> None:
    # PR 6 handover, PR 9: the committed fixtures are the generator's registry, each has a
    # recording folder, and run.json was recorded with the pinned (= loaded) prompts. Fast:
    # no replay (the real command runs in test_ci_command_passes_on_the_committed_repo).
    from evals import recordings
    from evals.generate.cases import by_name

    assert _committed_cases() == sorted(by_name())
    real = Path(run.__file__).resolve().parent / "recordings"  # RECORDINGS_DIR is patched
    folders = sorted(p.name for p in real.iterdir() if p.is_dir())
    assert folders == _committed_cases()
    settings = recordings.read_run(real)
    assert settings is not None
    assert settings.prompts == recordings.RECORDING_PROMPTS == recordings.current_prompts()


def test_private_fixtures_are_skipped_by_default(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures / "private", "acme_real_po")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_NO_FIXTURES
    assert "acme_real_po" not in err


def test_private_fixtures_count_with_include_private_and_names_stay_hidden(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures / "private", "acme_real_po")
    _case(fixtures, "clean_pdf")

    code, err = _main(capsys, "--replay", "--include-private", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert "clean_pdf" in err
    assert "acme_real_po" not in err
    assert "1 private" in err
    _assert_one_line(err)


@pytest.mark.parametrize(("source", "expected"), [(False, True), (True, False), (False, False)])
def test_incomplete_case_fails(
    source: bool, expected: bool, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "good_case")
    _case(fixtures, "broken_case", source=source, expected=expected)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert "broken_case" in err
    assert "good_case" not in err
    _assert_one_line(err)


def test_two_source_files_make_a_case_invalid(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    case = _case(tmp_path / "fixtures", "two_sources")
    (case / "source.png").write_bytes(b"\x89PNG")

    code, _ = _main(capsys, "--replay", "--fixtures", str(tmp_path / "fixtures"))

    assert code == run.EXIT_INVALID_FIXTURE


def test_a_directory_named_like_the_files_does_not_count(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    case = _case(tmp_path / "fixtures", "dirs_only", source=False, expected=False)
    (case / "source.pdf").mkdir()
    (case / "expected.json").mkdir()

    code, _ = _main(capsys, "--replay", "--fixtures", str(tmp_path / "fixtures"))

    assert code == run.EXIT_INVALID_FIXTURE


def test_unsafe_case_names_are_invalid_and_not_echoed(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "Customer Name PO#1")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert "Customer" not in err
    assert "1 with an unsafe name" in err
    _assert_one_line(err)


@pytest.mark.parametrize(
    "breakage",
    ["expected_not_json", "expected_schema", "meta_missing", "meta_not_synthetic", "meta_bad_path"],
)
def test_an_invalid_expected_or_meta_fails_without_echoing_it(
    breakage: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "good_case")
    case = _case(fixtures, "bad_case")
    _record("good_case")
    _record("bad_case")
    if breakage == "expected_not_json":
        (case / "expected.json").write_text(f"{{{_DOC_MARKER}", encoding="utf-8")
    elif breakage == "expected_schema":
        truth = _truth()
        truth["lines"][0]["qty"] = f"{_DOC_MARKER} 12 CS"
        (case / "expected.json").write_text(json.dumps(truth), encoding="utf-8")
    elif breakage == "meta_missing":
        (case / "meta.json").unlink()
    elif breakage == "meta_not_synthetic":
        meta = {**_META, "synthetic": False, "seed": _DOC_MARKER}
        (case / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    else:
        meta = {**_META, "not_scored": ["lines.5.qty"], "not_scored_reasons": {"lines.5.qty": "x"}}
        (case / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert err == "evals: 1 case(s) with an invalid expected.json or meta.json: bad_case\n"


def test_a_private_case_may_have_no_meta(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures / "private", "real_po", meta=False)
    _record("real_po", private=True)

    code, _, err = _run(capsys, "--replay", "--include-private", "--fixtures", str(fixtures))

    assert (code, err) == (0, "")


def test_missing_recordings_fail_and_list_the_cases(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    for name in ("b_case", "a_case", "c_case"):
        _case(fixtures, name)
    _record("c_case")
    _baseline()

    code, err = _main(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert "a_case, b_case" in err
    assert "c_case" not in err
    _assert_one_line(err)


def test_recordings_are_one_folder_per_case_and_the_old_layouts_do_not_count(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    recordings.write_run(RUN_SETTINGS)
    # PR 0b's placeholder (`<case>.<ext>` anywhere) and m1.md's first layout.
    nested = run.RECORDINGS_DIR / "extract_po.v1" / "model"
    nested.mkdir(parents=True)
    (nested / "clean_pdf.json").write_text("{}", encoding="utf-8")
    (run.RECORDINGS_DIR / "clean_pdf.json").write_text("{}", encoding="utf-8")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))
    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: 1 case(s) without a recording: clean_pdf\n"

    _record("clean_pdf")  # recordings/clean_pdf/<fingerprint>.json
    code, _, err = _run(capsys, "--replay", "--fixtures", str(fixtures))
    assert (code, err) == (0, "")


def test_a_case_folder_without_run_json_fails(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    (run.RECORDINGS_DIR / "run.json").unlink()

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: no recordings/run.json (the recording settings)\n"


def test_an_invalid_run_json_fails_without_echoing_it(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    (run.RECORDINGS_DIR / "run.json").write_text(f'{{"x": "{_DOC_MARKER}"}}', encoding="utf-8")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: recordings/run.json is invalid\n"


def test_recordings_made_with_another_prompt_fail(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # run.json names the prompts of the recording run (M1 PR 8, D5): any other hash is a
    # missing recording, with fixed text (no hash, no file content).
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    other = RUN_SETTINGS.model_copy(
        update={"prompts": {**RUN_SETTINGS.prompts, EXTRACT_PROMPT: "0" * 64}}
    )
    write_run_file(run.RECORDINGS_DIR, other)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: recordings were made with another prompt\n"


def test_a_request_with_no_cassette_fails_and_lists_the_case(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # The folder exists, but run.json now names another model: every fingerprint misses.
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    other = RUN_SETTINGS.model_copy(
        update={"extraction": RUN_SETTINGS.extraction.model_copy(update={"model": "other-model"})}
    )
    write_run_file(run.RECORDINGS_DIR, other)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: 1 case(s) with a request not recorded: clean_pdf\n"


def test_a_source_that_does_not_parse_fails_during_the_replay(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    case = _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    (case / "source.eml").unlink()
    (case / "source.pdf").write_bytes(b"%PDF-1.7\n" + _DOC_MARKER.encode() + b"\n%%EOF")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert err == "evals: 1 case(s) whose source does not parse: clean_pdf\n"


def test_no_baseline_fails(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")

    code, err = _main(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_NO_BASELINE
    assert "baseline" in err
    _assert_one_line(err)


@pytest.mark.parametrize("content", ["{}", f"[{_DOC_MARKER}", "fixture-hash"])
def test_an_unusable_baseline_fails(
    content: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    if content == "fixture-hash":
        _write_baseline(capsys, fixtures)
        data = json.loads(run.BASELINE_PATH.read_text(encoding="utf-8"))
        data["fixture_set_sha256"] = "0" * 64
        content = json.dumps(data)
    run.BASELINE_PATH.write_text(content, encoding="utf-8")

    code, err = _main(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_BASELINE_UNUSABLE
    assert err.startswith("evals: baseline ")
    _assert_one_line(err)


# --- replay mode: scored runs (PR 7) -------------------------------------------------------


def test_a_scored_replay_passes_without_a_baseline_when_not_gating(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Owner decision Q-PR7-1: local use, report only.
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")

    code, out, err = _run(capsys, "--replay", "--fixtures", str(fixtures))

    assert (code, err) == (0, "")
    assert not run.BASELINE_PATH.exists()
    assert out.startswith("evals: 1 case(s) scored (0 private), 0 failed extraction(s)\n")
    assert "  header accuracy           100.00 %  (2 / 2)\n" in out
    assert out.endswith("gate: not run (no --fail-on-regression)\n")
    assert len(list(run.REPORTS_DIR.glob(f"*-{EXTRACT_STEM}-claude-test-extract.json"))) == 1
    assert len(list(run.REPORTS_DIR.glob(f"*-{EXTRACT_STEM}-claude-test-extract.md"))) == 1


def test_write_baseline_then_the_gate_passes_and_a_changed_answer_fails(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")

    _write_baseline(capsys, fixtures)
    baseline = json.loads(run.BASELINE_PATH.read_text(encoding="utf-8"))
    assert baseline["case_count"] == 1
    assert baseline["models"] == {"extraction": "claude-test-extract", "mapping": "claude-test-map"}
    assert baseline["mode"] == "replay"
    assert _DOC_MARKER not in run.BASELINE_PATH.read_text(encoding="utf-8")
    assert "clean_pdf" not in run.BASELINE_PATH.read_text(encoding="utf-8")

    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))
    assert (code, err) == (0, "")
    assert out.endswith("gate: passed\n")

    # The model now invents a payment term: one more invented value fails.
    shutil.rmtree(run.RECORDINGS_DIR / "clean_pdf")
    _record("clean_pdf", answer=_truth(payment_terms="Net 30"))
    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))
    assert code == run.EXIT_REGRESSION
    assert err == "evals: regression against the baseline: invented\n"
    assert out.endswith("gate: FAILED: invented\n")


# --- exact baseline (OD3, M1-BASELINE-EXACT) -----------------------------------------------

_STALE_HINT = "(no regression; re-write it with --replay --write-baseline)"


def _edit_baseline(path: str, change: Any) -> tuple[Any, Any]:
    """Edit one field of the written baseline; `change` is a delta for counts, else the new
    value. Returns (the file's value now, the replay's value)."""
    data = json.loads(run.BASELINE_PATH.read_text(encoding="utf-8"))
    *parents, leaf = path.split(".")
    node = data
    for key in parents:
        node = node[key]
    replayed = node[leaf]
    node[leaf] = replayed + change if isinstance(replayed, int) else change
    run.BASELINE_PATH.write_text(json.dumps(data), encoding="utf-8")
    return node[leaf], replayed


@pytest.mark.parametrize(
    ("path", "change"),
    [
        ("invented.numerator", 1),  # qa's mutant: a loosened invented count
        ("invented.denominator", 1),
        ("correct_null.numerator", -1),
        ("lines.matched", -1),  # a lowered baseline F1: never a regression
        ("lines.expected", 1),
        ("lines.known_gap", 1),
        ("header_accuracy.denominator", 1),
        ("case_count", 1),
        ("failed_cases", 1),
        ("calls", 1),
        ("latency_ms", 1),
        ("cost_usd", "9.99"),
    ],
)
def test_a_baseline_count_unlike_the_replay_fails_the_gate_with_41(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, path: str, change: Any
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    _write_baseline(capsys, fixtures)
    before, after = _edit_baseline(path, change)

    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_BASELINE_STALE == 41
    assert err == (
        f"evals: baseline.json differs from the replay {_STALE_HINT}: {path} {before} -> {after}\n"
    )
    _assert_one_line(err)
    assert out.endswith(f"gate: FAILED: baseline differs from the replay: {path}\n")
    assert "clean_pdf" not in err + out


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("models.extraction", "claude-other-extract"),
        ("models.mapping", "claude-other-map"),
        ("mode", "live"),
        ("prompts", [{"prompt_version": "extract_po/v1", "sha256": "e" * 64}]),
    ],
)
def test_a_changed_name_fails_the_gate_with_41_and_never_prints_the_value(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, path: str, value: Any
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    _write_baseline(capsys, fixtures)
    _edit_baseline(path, value)

    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_BASELINE_STALE
    assert err == f"evals: baseline.json differs from the replay {_STALE_HINT}: {path}\n"
    for shown in ("claude-other", "claude-test-extract", "claude-test-map", "e" * 64, "live"):
        assert shown not in err
    for prompt in _prompt_hashes():
        assert prompt not in err + out


def _prompt_hashes() -> list[str]:
    from evals import baseline as baselines

    return [p.sha256 for p in baselines.prompt_refs()]


def test_every_difference_is_named_in_one_line_in_file_order(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    _write_baseline(capsys, fixtures)
    calls, replayed_calls = _edit_baseline("calls", 2)
    matched, replayed_matched = _edit_baseline("lines.matched", -1)
    _edit_baseline("models.mapping", "claude-other-map")

    code, _, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_BASELINE_STALE
    assert err == (
        f"evals: baseline.json differs from the replay {_STALE_HINT}: models.mapping, "
        f"lines.matched {matched} -> {replayed_matched}, calls {calls} -> {replayed_calls}\n"
    )


def test_a_regression_wins_over_a_stale_baseline(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    _write_baseline(capsys, fixtures)
    _edit_baseline("latency_ms", 5)
    # The model now invents a payment term: a regression, and the counts differ too.
    shutil.rmtree(run.RECORDINGS_DIR / "clean_pdf")
    _record("clean_pdf", answer=_truth(payment_terms="Net 30"))

    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_REGRESSION
    assert err == "evals: regression against the baseline: invented\n"
    assert out.endswith("gate: FAILED: invented\n")


def test_a_better_replay_than_the_baseline_fails_until_it_is_re_written(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # An improvement is no regression (40 never fires), but baseline.json must follow it
    # in the same PR; re-baseline by replay (Q-PR7-11) then passes.
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf", answer=_truth(payment_terms="Net 30"))
    _write_baseline(capsys, fixtures)
    shutil.rmtree(run.RECORDINGS_DIR / "clean_pdf")
    _record("clean_pdf")

    code, _, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))
    assert code == run.EXIT_BASELINE_STALE
    assert "invented.numerator 1 -> 0" in err

    _write_baseline(capsys, fixtures)
    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))
    assert (code, err) == (0, "")
    assert out.endswith("gate: passed\n")


def test_a_baseline_only_written_later_passes(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # created_at is never compared: a baseline written at another time still passes.
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    _write_baseline(capsys, fixtures)
    _edit_baseline("created_at", "2020-01-01T00:00:00Z")

    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert (code, err) == (0, "")
    assert out.endswith("gate: passed\n")


def test_a_failed_extraction_is_scored_not_skipped(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    _write_baseline(capsys, fixtures)
    # Refused: a billed call with no result. Every expected value is missed.
    shutil.rmtree(run.RECORDINGS_DIR / "clean_pdf")
    folder = run.RECORDINGS_DIR / "clean_pdf"
    from app.extraction.pipeline import extract_parsed
    from app.llm.fake import FakeLLMClient, FakeResponse, RecordingLLMClient

    client = RecordingLLMClient(
        FakeLLMClient([FakeResponse(raw_output=None, stop_reason="refusal")]),
        folder,
        before_write=allow_any_write,
    )
    run.complete(extract_parsed(client, _parsed(), RUN_SETTINGS.pipeline()))

    code, _, err = _run(capsys, "--replay", "--fixtures", str(fixtures))
    assert (code, err) == (0, "")
    code, _, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))
    assert code == run.EXIT_REGRESSION
    assert "header_accuracy" in err and "document_type_accuracy" in err


def test_the_runner_never_prints_contents_opens_a_socket_or_builds_the_adapter(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # The marker is in the source, the truth and the recorded answer; sockets and the
    # adapter are blocked by the autouse fixture (they would raise, failing the run).
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _case(fixtures / "private", "acme_real_po")
    _record("clean_pdf")
    _record("acme_real_po", private=True)
    assert _DOC_MARKER in json.dumps(_truth())

    code, out, err = _run(capsys, "--replay", "--include-private", "--fixtures", str(fixtures))
    assert (code, err) == (0, "")
    assert "acme_real_po" not in out

    _write_baseline(capsys, fixtures)
    shutil.rmtree(run.RECORDINGS_DIR / "clean_pdf")
    _record("clean_pdf", answer=_truth(payment_terms=_DOC_MARKER))
    code, out, err = _run(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))
    assert code == run.EXIT_REGRESSION
    _assert_one_line(err)
    assert _DOC_MARKER not in out


def test_a_coroutine_that_waits_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    import asyncio

    async def waits() -> None:
        await asyncio.sleep(0)

    with pytest.raises(run.SuspendedError):
        run.complete(waits())

    async def returns() -> int:
        return 7

    assert run.complete(returns()) == 7


# --- the owner rule: 0 only for a scored replay that passes --------------------------------


_KEYS = [None, "", " ", _KEY_VALUE]
_FIXTURE_STATES = ["absent_dir", "empty", "private_only", "incomplete", "complete"]
_BASELINES = ["none", "matching", "unusable", "regressing", "stale"]


def _build_fixtures(root: Path, state: str) -> Path:
    fixtures = root / "fixtures"
    if state == "absent_dir":
        return fixtures
    fixtures.mkdir()
    if state == "private_only":
        _case(fixtures / "private", "real_po")
    elif state == "incomplete":
        _case(fixtures, "clean_pdf")
        _case(fixtures, "no_expected", expected=False)
    elif state == "complete":
        _case(fixtures, "clean_pdf")
        _case(fixtures / "private", "real_po")
    return fixtures


def _build_baseline(capsys: pytest.CaptureFixture[str], fixtures: Path, kind: str) -> None:
    if kind == "none":
        return
    if kind == "unusable":
        _baseline()
        return
    code = run.main(["--replay", "--write-baseline", "--fixtures", str(fixtures)])
    capsys.readouterr()
    if code != 0:  # not a scorable layout: any file will do, the run fails earlier
        _baseline()
        return
    if kind == "regressing":
        data = json.loads(run.BASELINE_PATH.read_text(encoding="utf-8"))
        data["invented"]["numerator"] = 0  # the recorded answer invents one value
        run.BASELINE_PATH.write_text(json.dumps(data), encoding="utf-8")
    if kind == "stale":
        # OD3: no regression, but not the file --write-baseline wrote (exit 41).
        data = json.loads(run.BASELINE_PATH.read_text(encoding="utf-8"))
        data["lines"]["known_gap"] += 1
        run.BASELINE_PATH.write_text(json.dumps(data), encoding="utf-8")


_LIVE_ARMS = [
    # (extra arguments, scenario): scenario "plain" uses the answering client.
    (["--live"], "plain"),  # no --max-cost-usd: usage
    (["--live", "--max-cost-usd", "5"], "plain"),  # no --yes: 11
    (["--live", "--max-cost-usd", "5", "--yes"], "plain"),
    (["--live", "--max-cost-usd", "5", "--yes", "--record"], "plain"),
    (["--live", "--max-cost-usd", "0.000001", "--yes"], "plain"),  # 14
    (["--live", "--max-cost-usd", "5", "--yes"], "provider_error"),  # 15
    (["--live", "--max-cost-usd", "5", "--yes", "--record"], "prompt_changed"),  # 12
    (["--live", "--max-cost-usd", "5", "--yes", "--record"], "nondeterministic"),  # 16
]


def _passes(state: str, recorded: bool, baseline: str, argv: list[str], scenario: str) -> bool:
    private = "--include-private" in argv
    gated = "--fail-on-regression" in argv
    if argv[0] == "--live":
        if gated or "--max-cost-usd" not in argv or "--yes" not in argv:
            return False  # a usage error (Q-PR8-5, D3), or not confirmed (11)
        if "0.000001" in argv or scenario != "plain":
            return False  # over budget, a provider error, an unpinned prompt, a replay drift
        if "--record" in argv and recorded:
            return False  # the case folders exist already (13)
        return state == "complete" or (state == "private_only" and private)
    if not recorded:
        return False
    if private and gated:
        return False  # a usage error (Q-PR7-5)
    if state == "private_only":
        return private  # the private case alone, scored (report only)
    return state == "complete" and (not gated or baseline == "matching")


def _nondeterministic_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every second parse of the same bytes gives other text: the request fingerprints
    differ between the live run and its replay (risk R5)."""
    import dataclasses

    seen: set[bytes] = set()

    def parse(data: bytes) -> ParsedDocument:
        document = parse_document(data)
        if data in seen and document.text is not None:
            return dataclasses.replace(document, text=document.text + " ")
        seen.add(data)
        return document

    monkeypatch.setattr(run, "parse_source", parse)


def _run_live_arm(
    capsys: pytest.CaptureFixture[str],
    root: Path,
    argv: list[str],
    scenario: str,
    key: str | None,
    arm: int,
) -> tuple[int, str]:
    with pytest.MonkeyPatch.context() as patch:
        _event_loop_sockets(patch)
        _live_env(
            patch,
            _Answers(LLMError("llm_auth")) if scenario == "provider_error" else _Answers(),
            key,
        )
        if "--record" in argv:
            # A fresh copy of the layout's recordings: the arms never change the layout.
            fresh = root / f"recordings-arm-{arm}"
            if run.RECORDINGS_DIR.exists():
                shutil.copytree(run.RECORDINGS_DIR, fresh)
            patch.setattr(run, "RECORDINGS_DIR", fresh)
        if scenario == "prompt_changed":
            patch.setitem(recordings.RECORDING_PROMPTS, EXTRACT_PROMPT, "0" * 64)
        if scenario == "nondeterministic":
            _nondeterministic_parse(patch)
        code, _, err = _run(capsys, *argv)
    return code, err


def test_only_a_scored_run_that_passes_returns_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Every combination, in one test: each filesystem layout is built once (Windows file
    # creation dominates), then every mode / key / flag combination runs against it. Live
    # arms use an injected client; their recordings go to a fresh copy per arm.
    layouts = itertools.product(_FIXTURE_STATES, [False, True], _BASELINES)
    replay_flags = list(
        itertools.product(
            _KEYS,
            [False, True],  # --include-private
            [False, True],  # --fail-on-regression
        )
    )
    seen: set[int] = set()
    passed = 0
    arm = 0
    for i, (state, recorded, baseline) in enumerate(layouts):
        root = tmp_path / str(i)
        root.mkdir()
        monkeypatch.setattr(run, "RECORDINGS_DIR", root / "recordings")
        monkeypatch.setattr(run, "BASELINE_PATH", root / "baseline.json")
        monkeypatch.setattr(run, "REPORTS_DIR", root / "reports")
        monkeypatch.setattr(run, "FIXTURES_DIR", root / "fixtures")
        monkeypatch.delenv("LLM_API_KEY", raising=False)
        fixtures = _build_fixtures(root, state)
        if recorded:
            # The answer invents a payment term, so a baseline can be stricter than it.
            for name in ("clean_pdf", "no_expected"):
                _record(name, answer=_truth(payment_terms="Net 30"))
            _record("real_po", private=True)
        _build_baseline(capsys, fixtures, baseline)
        arms: list[tuple[list[str], str, str | None]] = []
        for key, private, regression in replay_flags:
            extra = ["--include-private"] if private else []
            extra += ["--fail-on-regression"] if regression else []
            arms.append((["--replay", *extra], "plain", key))
            arms.append((["--live", "--max-cost-usd", "5", *extra], "plain", key))
        for live, scenario in _LIVE_ARMS:
            for private, regression in itertools.product([False, True], [False, True]):
                extra = ["--include-private"] if private else []
                extra += ["--fail-on-regression"] if regression else []
                arms.append(([*live, *extra], scenario, _KEY_VALUE))
        for mode_argv, scenario, key in arms:
            argv = [*mode_argv, "--fixtures", str(fixtures)]
            if argv[0] == "--live":
                arm += 1
                code, err = _run_live_arm(capsys, root, argv, scenario, key, arm)
            else:
                if key is None:
                    monkeypatch.delenv("LLM_API_KEY", raising=False)
                else:
                    monkeypatch.setenv("LLM_API_KEY", key)
                code, _, err = _run(capsys, *argv)

            context = (state, recorded, baseline, argv, scenario, key is not None)
            expected = _passes(state, recorded, baseline, argv, scenario)
            assert (code == 0) == expected, (context, err)
            if code == 0:
                assert err == "", context
                passed += 1
            else:
                assert code in _EXIT_CODES.values(), context
                _assert_one_line(err)
            seen.add(code)
        # A live run never writes the baseline or into the layout's own recordings.
        assert (root / "recordings").exists() == recorded

    # The loop really reached every outcome.
    assert seen == {0, *_EXIT_CODES.values()}
    assert passed > 0


@pytest.mark.parametrize("code", [0, run.EXIT_REGRESSION])
def test_running_as_a_module_exits_with_mains_code(
    monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    # The wiring only: run_cli exits with whatever main returns (the real replay is
    # test_ci_command_passes_on_the_committed_repo).
    seen: list[object] = []

    def fake_main(argv: object = None) -> int:
        seen.append(argv)
        return code

    monkeypatch.setattr(sys, "argv", ["evals.run", "--replay", "--fail-on-regression"])
    monkeypatch.setattr(run, "main", fake_main)

    with pytest.raises(SystemExit) as exc:
        run.run_cli()

    assert exc.value.code == code
    assert len(seen) == 1


# --- the real entry point, exactly as CI runs it (sec M1) ----------------------------------


# A full replay of the committed cases: 163 s measured on the owner's Windows machine
# (one parse child per case), under the 3 min of owner decision Q-PR9-6; headroom above it.
_FULL_REPLAY_TIMEOUT_S = 420


def _entry_point(*argv: str, timeout: float = 50) -> subprocess.CompletedProcess[str]:
    # CI: `uv run python -m evals.run ...` in apps/api, no -I, no LLM_API_KEY.
    env = {k: v for k, v in os.environ.items() if k not in {"LLM_API_KEY", "PYTHONSAFEPATH"}}
    return subprocess.run(  # noqa: S603 - this interpreter, fixed arguments
        [sys.executable, "-m", "evals.run", *argv],
        cwd=_API_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


@pytest.mark.timeout(_FULL_REPLAY_TIMEOUT_S + 30)
def test_ci_command_passes_on_the_committed_repo() -> None:
    # sec M1 of PR 0b: the entry point exactly as CI runs it. A full, gated replay of the
    # committed recordings against the committed baseline: exit 0, nothing on stderr.
    proc = _entry_point("--replay", "--fail-on-regression", timeout=_FULL_REPLAY_TIMEOUT_S)

    assert proc.returncode == 0, proc.stderr
    assert proc.stderr == ""
    from evals.generate.cases import by_name

    assert proc.stdout.startswith(f"evals: {len(by_name())} case(s) scored (0 private)")
    assert proc.stdout.rstrip().endswith("gate: passed")
    # The replay equals the committed baseline exactly, not just "no drop": a PR that
    # lowers baseline.json must also show a matching change in the code (PR 9 `sec` L2).
    from evals import baseline as baselines

    committed = baselines.load(Path(run.__file__).resolve().parent / "baseline.json")
    ratios = {
        "header accuracy": committed.header_accuracy,
        "line field accuracy": committed.line_field_accuracy,
        "document_type accuracy": committed.document_type_accuracy,
        "invented values": committed.invented,
        "correct nulls": committed.correct_null,
    }
    for label, ratio in ratios.items():
        line = f"({ratio.numerator} / {ratio.denominator})"
        assert any(
            r.strip().startswith(label) and r.endswith(line) for r in proc.stdout.splitlines()
        ), label
    counts = {
        "extra lines": committed.lines.extra,
        "known-gap lines": committed.lines.known_gap,
        "calls": committed.calls,
    }
    for label, value in counts.items():
        assert re.search(rf"^  {re.escape(label)} +{value}\b", proc.stdout, re.MULTILINE), label


def test_help_through_the_entry_point_exits_usage() -> None:
    proc = _entry_point("--help")

    assert proc.returncode == run.EXIT_USAGE
    assert "--replay" in proc.stdout


# --- private recordings and the ignore rules (sec M2, L2) ----------------------------------


def test_private_fixtures_and_recordings_are_gitignored() -> None:
    git = shutil.which("git")
    assert git, "git is needed (CI's checkout has it)"
    paths = ["apps/api/evals/fixtures/private/x", "apps/api/evals/recordings/private/x"]
    proc = subprocess.run(  # noqa: S603 - git found on PATH, fixed arguments
        [git, "check-ignore", "--no-index", "-v", *paths],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    ignored = {line.split("\t", 1)[1] for line in proc.stdout.splitlines()}
    assert ignored == set(paths)


def test_a_private_case_needs_its_recording_under_recordings_private(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures / "private", "real_po")
    _record("real_po")  # public location: does not count for a private case
    _baseline()

    code, err = _main(capsys, "--replay", "--include-private", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert "1 private" in err
    assert "real_po" not in err

    _record("real_po", private=True)
    code, out, err = _run(capsys, "--replay", "--include-private", "--fixtures", str(fixtures))

    assert (code, err) == (0, "")
    assert "real_po" not in out


def test_a_public_case_ignores_recordings_under_recordings_private(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf", private=True)
    nested = run.RECORDINGS_DIR / "Private" / "deeper"  # any case of the folder name
    nested.mkdir(parents=True)
    (nested / "clean_pdf.json").write_text("{}", encoding="utf-8")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert "clean_pdf" in err


@pytest.mark.parametrize("parts", [("Private",), ("private", "sub"), ("x", "PRIVATE", "y")])
def test_a_fixtures_path_through_a_private_folder_hides_names(
    parts: tuple[str, ...], capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path.joinpath(*parts)
    _case(fixtures, "customer_po")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert "customer_po" not in err
    assert "1 private" in err
    _assert_one_line(err)

    _record("customer_po", private=True)
    code, out, err = _run(capsys, "--replay", "--fixtures", str(fixtures))

    assert (code, err) == (0, "")
    assert "customer_po" not in out


def test_a_path_resolving_into_the_private_fixtures_hides_names(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures_dir = tmp_path / "fixtures"
    monkeypatch.setattr(run, "FIXTURES_DIR", fixtures_dir)
    _case(fixtures_dir / "private", "customer_po")
    alias = tmp_path / "alias"
    _symlink(alias, fixtures_dir / "private", is_dir=True)

    code, err = _main(capsys, "--replay", "--fixtures", str(alias))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert "customer_po" not in err
    assert "1 private" in err


# --- exact recording match (sec L1) --------------------------------------------------------


def test_recordings_match_the_case_name_exactly(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean")
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    (run.RECORDINGS_DIR / "clean_pdf" / "clean.json").write_text("{}", encoding="utf-8")

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: 1 case(s) without a recording: clean\n"


# --- symlinks (sec L3) ---------------------------------------------------------------------


def test_a_symlinked_case_directory_is_skipped(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    outside = _case(tmp_path / "elsewhere", "outside_case")
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    _symlink(fixtures / "linked_case", outside, is_dir=True)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_NO_FIXTURES
    assert "outside" not in err


@pytest.mark.parametrize("name", ["source.pdf", "expected.json"])
def test_a_file_symlinked_outside_the_fixtures_is_invalid(
    name: str, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "secret_target_dir" / name
    target.parent.mkdir()
    target.write_text(_DOC_MARKER, encoding="utf-8")
    fixtures = tmp_path / "fixtures"
    case = _case(
        fixtures, "linked_file", source=name != "source.pdf", expected=name != "expected.json"
    )
    _symlink(case / name, target, is_dir=False)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert "linked_file" in err
    assert "secret_target_dir" not in err
    _assert_one_line(err)


def test_a_meta_symlinked_outside_the_fixtures_is_invalid(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    target = tmp_path / "secret_target_dir" / "meta.json"
    target.parent.mkdir()
    target.write_text(json.dumps(_META), encoding="utf-8")
    fixtures = tmp_path / "fixtures"
    case = _case(fixtures, "linked_meta", meta=False)
    _symlink(case / "meta.json", target, is_dir=False)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert "secret_target_dir" not in err


def test_a_private_folder_symlinked_outside_the_fixtures_is_invalid(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    _case(tmp_path / "secret_target_dir", "real_po")
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    _symlink(fixtures / "private", tmp_path / "secret_target_dir", is_dir=True)

    code, err = _main(capsys, "--replay", "--include-private", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert "secret_target_dir" not in err
    assert "real_po" not in err
    assert "1 private" in err


def test_a_symlink_inside_the_fixtures_root_is_allowed(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    fixtures = tmp_path / "fixtures"
    first = _case(fixtures, "first")
    second = _case(fixtures, "second", source=False)
    _symlink(second / "source.eml", first / "source.eml", is_dir=False)

    code, _ = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows only")
def test_a_junction_case_directory_is_skipped(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import _winapi

    outside = _case(tmp_path / "elsewhere", "outside_case")
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    _winapi.CreateJunction(str(outside), str(fixtures / "linked_case"))

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_NO_FIXTURES
    assert "outside" not in err and "linked_case" not in err


# --- size caps before reading (sec L) ------------------------------------------------------


def test_an_oversized_expected_json_is_an_invalid_case(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals import cases

    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    monkeypatch.setattr(cases, "MAX_JSON_BYTES", 64)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_INVALID_FIXTURE
    assert err == "evals: 1 case(s) with an invalid expected.json or meta.json: clean_pdf\n"


def test_an_oversized_baseline_is_unusable(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals import baseline

    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    _write_baseline(capsys, fixtures)
    monkeypatch.setattr(baseline, "MAX_BASELINE_BYTES", 64)

    code, err = _main(capsys, "--replay", "--fail-on-regression", "--fixtures", str(fixtures))

    assert code == run.EXIT_BASELINE_UNUSABLE
    assert err == "evals: baseline is too large\n"


def test_an_oversized_cassette_is_a_request_not_recorded(
    capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.llm import fake

    fixtures = tmp_path / "fixtures"
    _case(fixtures, "clean_pdf")
    _record("clean_pdf")
    monkeypatch.setattr(fake, "MAX_CASSETTE_BYTES", 64)

    code, err = _main(capsys, "--replay", "--fixtures", str(fixtures))

    assert code == run.EXIT_MISSING_RECORDINGS
    assert err == "evals: 1 case(s) with a request not recorded: clean_pdf\n"
