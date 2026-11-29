"""End to end (M1 PR 7 T9): committed cases, oracle answers, the real parse child, the gate.

Seven committed cases (one per input type, a known-gap sheet and a not-a-PO) are recorded
with `RecordingLLMClient(FakeLLMClient)` answering the truth (`expected.json`, or the
sheet's oracle mapping) into tmp. The runner then replays them exactly as CI would:
`parse_isolated` (a child process), `extract_parsed`, `ReplayLLMClient`. Nothing touches
the repo's recordings, baseline or reports; no socket is opened; no real adapter is built.
"""

import json
import shutil
import socket
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from evals import recordings, run
from tests.evals.replay_support import RUN_SETTINGS, oracle_answer, record
from tests.evals.support import parsed

CASES = (
    "pdf_grid_basic",  # pdf, text layer
    "scan_png_screenshot",  # png, image only
    "scan_jpg_phone_photo",  # jpg, image only
    "eml_plain_inline_table",  # eml
    "csv_semicolon_delimiter",  # csv
    "xlsx_mid_table_subtotal",  # xlsx, known gap M1-SHEET-TAIL (one extra line)
    "notpo_invoice_pdf",  # not a PO
)


@dataclass(frozen=True)
class Recorded:
    root: Path
    fixtures: Path
    recordings: Path
    baseline: Path
    report: dict[str, Any]


def _guards(patch: pytest.MonkeyPatch, root: Path, recordings_dir: Path) -> None:
    def _no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the eval runner must not open sockets")

    def _no_adapter(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("replay must never build the real provider adapter")

    from app.llm import factory
    from app.llm.providers import anthropic

    patch.setattr(socket, "socket", _no_network)
    patch.setattr(socket, "create_connection", _no_network)
    patch.setattr(anthropic.AnthropicLLMClient, "__init__", _no_adapter)
    patch.setattr(factory, "create_llm_client", _no_adapter)
    patch.setattr(run, "RECORDINGS_DIR", recordings_dir)
    patch.setattr(run, "BASELINE_PATH", root / "baseline.json")
    patch.setattr(run, "REPORTS_DIR", root / "reports")
    # The tmp copy stands in for the committed fixtures root (only its cases are public).
    patch.setattr(run, "FIXTURES_DIR", root / "fixtures")
    patch.delenv("LLM_API_KEY", raising=False)


def _main(capsys: pytest.CaptureFixture[str] | None, *argv: str) -> tuple[int, str, str]:
    code = run.main(list(argv))
    if capsys is None:
        return code, "", ""
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Recorded]:
    root = tmp_path_factory.mktemp("replay_e2e")
    fixtures = root / "fixtures"
    for name in CASES:
        shutil.copytree(run.FIXTURES_DIR / name, fixtures / name)
    recordings_dir = root / "recordings"
    for name in CASES:
        # Recorded from the in-process parse; replay parses in the child: the
        # fingerprints only match if both give the same document.
        folder = recordings_dir / name
        record(parsed(name), [oracle_answer(name)], folder)
    recordings.write_run(recordings_dir, RUN_SETTINGS)

    with pytest.MonkeyPatch.context() as patch:
        _guards(patch, root, recordings_dir)
        code = run.main(["--replay", "--write-baseline", "--fixtures", str(fixtures)])
    assert code == 0
    (report_file,) = (root / "reports").glob("*.json")
    yield Recorded(
        root=root,
        fixtures=fixtures,
        recordings=recordings_dir,
        baseline=root / "baseline.json",
        report=json.loads(report_file.read_text(encoding="utf-8")),
    )


def test_oracle_answers_replay_at_100_percent_on_every_scored_field(recorded: Recorded) -> None:
    totals = recorded.report["totals"]

    assert totals["cases"] == len(CASES)
    assert totals["failed"] == 0
    assert totals["header_correct"] == totals["header_scored"] > 0
    assert totals["line_correct"] == totals["line_scored"] > 0
    assert totals["document_type_correct"] == totals["document_type_scored"] == len(CASES)
    assert totals["invented"] == 0
    assert totals["correct_null"] == totals["null_truth"]
    assert totals["lines_matched"] == totals["lines_expected"]
    assert totals["lines_extra"] == 0
    assert totals["rates"]["line_f1"] == "1.000000"
    for case in recorded.report["cases"]:
        outcomes = {f["outcome"] for f in case["fields"]}
        assert outcomes <= {"correct", "correct_null"}, case["case"]


def test_the_known_gap_line_is_reported_and_kept_out_of_the_gated_numbers(
    recorded: Recorded,
) -> None:
    by_case = {c["case"]: c for c in recorded.report["cases"]}
    gap = by_case["xlsx_mid_table_subtotal"]

    assert gap["counts"]["lines_known_gap"] == 1
    assert gap["counts"]["lines_extra"] == 0
    assert len(gap["alignment"]["known_gap"]) == 1
    assert recorded.report["totals"]["lines_known_gap"] == 1
    assert recorded.report["totals"]["rates"]["line_f1_with_known_gap"] != "1.000000"
    assert recorded.report["by_tag"]["long_sheet"]["lines_known_gap"] == 1


def test_the_warnings_equal_the_meta_and_every_tag_is_reported(recorded: Recorded) -> None:
    totals = recorded.report["totals"]
    assert totals["warnings_missing"] == totals["warnings_unexpected"] == 0
    assert totals["warnings_matched"] > 0  # rows_skipped of the sheets
    assert totals["input_warnings_missing"] == totals["input_warnings_unexpected"] == 0
    # Grounded only for text inputs: the two scans add nothing to the denominator.
    assert totals["raw_text_checked"] > 0
    assert recorded.report["by_tag"]["scan"]["raw_text_checked"] == 0
    assert set(recorded.report["by_tag"]) >= {"clean_pdf", "scan", "eml", "sheet", "not_a_po"}


def test_the_written_baseline_holds_counts_only(recorded: Recorded) -> None:
    text = recorded.baseline.read_text(encoding="utf-8")
    data = json.loads(text)

    assert data["case_count"] == len(CASES)
    assert data["lines"]["known_gap"] == 1
    assert data["invented"]["numerator"] == 0
    for name in CASES:
        assert name not in text
    assert "Brindlewood" not in text  # pdf_grid_basic's customer


def test_the_gate_passes_against_the_matching_baseline(
    recorded: Recorded, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _guards(monkeypatch, recorded.root, recorded.recordings)

    code, out, err = _main(
        capsys, "--replay", "--fail-on-regression", "--fixtures", str(recorded.fixtures)
    )

    assert (code, err) == (0, "")
    assert out.endswith("gate: passed\n")
    assert "Brindlewood" not in out
    assert not any(name in out for name in CASES)


def _null_text_field(answer: dict[str, Any]) -> str:
    for name in ("notes", "payment_terms", "requested_ship_date_raw", "customer_name"):
        if answer["header"][name] is None:
            return name
    raise AssertionError("no null header text field to invent")


def test_one_edited_cassette_answer_fails_the_gate(
    recorded: Recorded,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    copy = tmp_path / "recordings"
    shutil.copytree(recorded.recordings, copy)
    (cassette,) = (copy / "eml_plain_inline_table").glob("*.json")
    data = json.loads(cassette.read_text(encoding="utf-8"))
    answer = json.loads(data["raw_output"])
    answer["header"][_null_text_field(answer)] = "Invented by the edit"
    data["raw_output"] = json.dumps(answer)
    cassette.write_text(json.dumps(data), encoding="utf-8")
    _guards(monkeypatch, recorded.root, copy)

    code, out, err = _main(
        capsys, "--replay", "--fail-on-regression", "--fixtures", str(recorded.fixtures)
    )

    assert code == run.EXIT_REGRESSION
    assert err == "evals: regression against the baseline: invented\n"
    assert "Invented by the edit" not in out + err
