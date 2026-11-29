"""The console summary and the report files (M1 PR 7 T8, Q-PR7-10)."""

import json
import shutil
import subprocess
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

from app.extraction.grounding import ExtractionWarning, WarningDetails
from evals import report, scoring
from evals.baseline import Regression
from tests.evals import builders

_REPO_ROOT = Path(__file__).resolve().parents[4]
_MARKER = "VALUE-MARKER-5d1e"
_PRIVATE_NAME = "acme_customer_po"
_PRIVATE_TAG = "acme_corp_only_tag"


def _run() -> scoring.RunScore:
    truth = builders.extraction(notes=f"Leave at dock {_MARKER}")
    guess = builders.extraction(notes="Leave at dock", payment_terms=f"Net {_MARKER}")
    warning = ExtractionWarning(
        code="rows_skipped",
        path="lines",
        details=WarningDetails(rows=(9,), texts=(f"Total | {_MARKER}",)),
    )
    public = scoring.score_case(
        name="pdf_case",
        private=False,
        meta=builders.meta(),
        expected=truth,
        result=builders.result(guess, warnings=(warning,)),
        input_warnings=("encoding_guessed",),
        source_text=None,
    )
    private = scoring.score_case(
        name=_PRIVATE_NAME,
        private=True,
        meta=builders.meta(tags=[_PRIVATE_TAG]),
        expected=truth,
        result=builders.result(guess, warnings=(warning,)),
        input_warnings=("encoding_guessed",),
        source_text=None,
    )
    return scoring.aggregate([public, private])


def _info(*, gated: bool = False, regressions: tuple[Regression, ...] = ()) -> report.RunInfo:
    return report.RunInfo(
        created_at=datetime(2026, 11, 29, 8, 30, 5, tzinfo=UTC),
        extraction_model="claude-test-extract",
        mapping_model="claude-test-map",
        prompts={"extract_po/v1": "a" * 64},
        fixture_set_sha256="b" * 64,
        gated=gated,
        regressions=regressions,
    )


def test_the_console_summary_has_no_values_and_no_case_names() -> None:
    text = report.summary(_run(), _info())

    assert _MARKER not in text
    assert _PRIVATE_NAME not in text
    assert _PRIVATE_TAG not in text  # a private case is only ever tagged "private"
    assert "pdf_case" not in text  # no case names at all
    assert text.startswith("evals: 2 case(s) scored (1 private), 0 failed extraction(s)\n")
    assert "    private " in text
    assert "invented values" in text


def test_the_summary_shows_the_gate_result() -> None:
    assert report.summary(_run(), _info()).endswith("gate: not run (no --fail-on-regression)\n")
    assert report.summary(_run(), _info(gated=True)).endswith("gate: passed\n")
    failed = _info(gated=True, regressions=(Regression("invented", 0, 2),))
    assert report.summary(_run(), failed).endswith("gate: FAILED: invented\n")


def test_percentages_are_two_decimals_and_na_without_a_denominator() -> None:
    assert report.percent(Fraction(1, 3)) == "33.33 %"
    assert report.percent(None) == "n/a"


def test_files_land_in_the_reports_dir_with_a_utc_model_name(tmp_path: Path) -> None:
    json_path, md_path = report.write(tmp_path / "reports", _run(), _info())

    assert (
        json_path
        == tmp_path / "reports" / "20261129T083005Z-extract_po-v1-claude-test-extract.json"
    )
    assert md_path == json_path.with_suffix(".md")
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["report_version"] == 1
    assert data["created_at"] == "2026-11-29T08:30:05Z"
    assert data["totals"]["cases"] == 2
    assert data["totals"]["rates"]["invented_rate"] is not None
    assert data["by_field"]["header.notes"]["wrong"] == 2


def test_an_unsafe_model_id_never_reaches_the_file_name(tmp_path: Path) -> None:
    info = report.RunInfo(
        created_at=_info().created_at,
        extraction_model="../../Evil Model",
        mapping_model="m",
        prompts={},
        fixture_set_sha256="b" * 64,
        gated=False,
    )
    json_path, _ = report.write(tmp_path, _run(), info)
    assert json_path.parent == tmp_path
    assert json_path.name == "20261129T083005Z-extract_po-v1-.._.._evil_model.json"


def test_public_cases_show_values_and_private_cases_outcomes_only(tmp_path: Path) -> None:
    json_path, md_path = report.write(tmp_path, _run(), _info())
    data = json.loads(json_path.read_text(encoding="utf-8"))
    public, private = data["cases"]

    assert public["case"] == "pdf_case"
    notes = next(f for f in public["fields"] if f["path"] == "header.notes")
    assert notes == {
        "path": "header.notes",
        "outcome": "wrong",
        "expected": f"Leave at dock {_MARKER}",
        "predicted": "Leave at dock",
    }
    assert public["warnings"]["unexpected"][0]["details"]["texts"] == [f"Total | {_MARKER}"]
    assert public["input_warnings"]["unexpected"] == ["encoding_guessed"]

    assert private["case"] == "private-1"
    assert private["tags"] == ["private"]
    assert all(set(f) == {"path", "outcome"} for f in private["fields"])
    assert "warnings" not in private and "input_warnings" not in private
    private_text = json.dumps(private)
    assert _MARKER not in private_text
    assert _PRIVATE_NAME not in json_path.read_text(encoding="utf-8")

    md = md_path.read_text(encoding="utf-8")
    assert _PRIVATE_NAME not in md
    assert _PRIVATE_TAG not in md
    assert "## private-1" in md
    assert _MARKER in md.split("## private-1")[0]  # the public section only
    assert _MARKER not in md.split("## private-1")[1]


def test_private_cases_are_numbered_in_run_order() -> None:
    run = _run()
    cases = (run.cases[1], run.cases[0], run.cases[1])
    assert report.labels(cases) == ["private-1", "pdf_case", "private-2"]


def test_git_ignores_the_reports() -> None:
    git = shutil.which("git")
    assert git
    path = "apps/api/evals/reports/20261129T083005Z-extract_po-v1-m.json"
    proc = subprocess.run(  # noqa: S603 - git found on PATH, fixed arguments
        [git, "check-ignore", "--no-index", path],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == path
