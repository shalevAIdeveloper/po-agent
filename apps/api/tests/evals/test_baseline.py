"""The baseline format and the regression gate (M1 PR 7 T5, ADR 0015, Q8, Q-PR7-2)."""

import json
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from app.llm.prompts import load_prompt
from evals import baseline as bl
from evals import scoring
from evals.scoring import Counts

_HASH = "a" * 64
_MODELS = bl.Models(extraction="claude-test-extract", mapping="claude-test-map")


def _counts(**fields: Any) -> Counts:
    base: dict[str, Any] = {
        "cases": 10,
        "header_correct": 900,
        "header_scored": 1000,
        "line_correct": 1800,
        "line_scored": 2000,
        "document_type_correct": 10,
        "document_type_scored": 10,
        "invented": 3,
        "null_truth": 1500,
        "correct_null": 1497,
        "lines_expected": 200,
        "lines_matched": 190,
        "lines_extra": 4,
        "lines_known_gap": 2,
    }
    base.update(fields)
    return Counts(**base)


def _run(counts: Counts | None = None) -> scoring.RunScore:
    return scoring.RunScore(cases=(), totals=counts or _counts(), by_tag={}, by_field={})


def _baseline(counts: Counts | None = None) -> bl.Baseline:
    return bl.from_run(
        _run(counts),
        fixture_set_sha256=_HASH,
        models=_MODELS,
        mode="replay",
        created_at=datetime(2026, 11, 29, 12, 0, tzinfo=UTC),
    )


def test_a_baseline_round_trips(tmp_path: Path) -> None:
    baseline = _baseline()
    path = tmp_path / "baseline.json"

    bl.write(path, baseline)

    assert bl.load(path) == baseline
    raw = path.read_bytes()
    assert raw.endswith(b"\n") and b"\r\n" not in raw
    data = json.loads(raw)
    assert data["baseline_version"] == "eval_baseline.v1"
    assert data["header_accuracy"] == {"numerator": 900, "denominator": 1000}
    assert data["lines"] == {"expected": 200, "matched": 190, "extra": 4, "known_gap": 2}
    assert data["created_at"] == "2026-11-29T12:00:00Z"


def test_a_baseline_names_the_prompts_and_their_hashes() -> None:
    prompts = {p.prompt_version: p.sha256 for p in _baseline().prompts}
    assert prompts == {
        "extract_po/v2": load_prompt("extract_po", 2).sha256,
        "map_columns/v1": load_prompt("map_columns", 1).sha256,
    }


def test_a_baseline_holds_counts_only_no_rates_values_or_case_names() -> None:
    keys = set(bl.Baseline.model_fields)
    assert keys == {
        "baseline_version",
        "scoring_version",
        "schema_version",
        "prompts",
        "models",
        "fixture_set_sha256",
        "case_count",
        "created_at",
        "mode",
        "header_accuracy",
        "line_field_accuracy",
        "document_type_accuracy",
        "lines",
        "invented",
        "correct_null",
        "failed_cases",
        "calls",
        "latency_ms",
        "cost_usd",
    }


def test_a_private_case_can_never_go_into_a_baseline() -> None:
    from tests.evals import builders

    case = scoring.score_case(
        name="x",
        private=True,
        meta=None,
        expected=builders.extraction(),
        result=builders.result(builders.extraction()),
        input_warnings=(),
        source_text=None,
    )
    with pytest.raises(ValueError, match="public cases only"):
        bl.from_run(
            scoring.aggregate([case]),
            fixture_set_sha256=_HASH,
            models=_MODELS,
            mode="replay",
            created_at=datetime(2026, 11, 29, tzinfo=UTC),
        )


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"not json {", "not readable JSON"),
        (b"\xff\xfe\x00", "not readable JSON"),
        (b"[]", "malformed"),
        (b'{"baseline_version": "eval_baseline.v2"}', "not eval_baseline.v1"),
        (b"{}", "not eval_baseline.v1"),
        (b'{"baseline_version": "eval_baseline.v1"}', "malformed"),
    ],
)
def test_an_unreadable_or_foreign_baseline_is_unusable(
    content: bytes, reason: str, tmp_path: Path
) -> None:
    path = tmp_path / "baseline.json"
    path.write_bytes(content)

    with pytest.raises(bl.BaselineError, match=reason):
        bl.load(path)


@pytest.mark.parametrize(
    "change",
    [
        {"surprise": "SECRET-VALUE"},  # an unknown key (B13)
        {"header_accuracy": {"numerator": 11, "denominator": 10}},  # B9
        {"invented": {"numerator": 2, "denominator": 1}},  # B9
        {"header_accuracy": {"numerator": -1, "denominator": 10}},
        {"case_count": 0},
        {"created_at": "2026-11-29T12:00:00+02:00"},  # not UTC (B10)
        {"created_at": "2026-11-29T12:00:00"},  # naive (B10)
        {"fixture_set_sha256": "not-a-hash"},
        {"cost_usd": "1e3"},
        {"models": {"extraction": "SECRET-VALUE", "mapping": "claude-test-map"}},
    ],
)
def test_a_malformed_baseline_is_unusable_and_its_content_is_never_echoed(
    change: dict[str, Any], tmp_path: Path
) -> None:
    # Only the one change: the rest of the file is a valid baseline, so each case fails
    # for its own reason (a second planted fault hid B9, B10 and B13).
    data = _baseline().model_dump(mode="json")
    bl.Baseline.model_validate(data)
    data.update(change)
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(bl.BaselineError) as caught:
        bl.load(path)

    assert str(caught.value) == "baseline is malformed"
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("scoring_version", "eval_scoring.v0", "another scoring_version"),
        ("schema_version", "po_extraction.v2", "another schema_version"),
        ("fixture_set_sha256", "b" * 64, "another fixture set"),
    ],
)
def test_a_baseline_for_other_rules_or_fixtures_is_unusable(
    field: str, value: str, reason: str
) -> None:
    baseline = _baseline().model_copy(update={field: value})

    with pytest.raises(bl.BaselineError, match=reason):
        bl.check_usable(baseline, _HASH)


def test_a_matching_baseline_is_usable() -> None:
    bl.check_usable(_baseline(), _HASH)


def test_the_same_counts_pass_the_gate() -> None:
    assert bl.gate(_baseline(), _counts()) == []


@pytest.mark.parametrize(
    ("field", "scored", "metric"),
    [
        ("header_correct", "header_scored", "header_accuracy"),
        ("line_correct", "line_scored", "line_field_accuracy"),
    ],
)
def test_a_drop_of_more_than_half_a_point_fails_and_less_passes(
    field: str, scored: str, metric: str
) -> None:
    baseline = _baseline(_counts(**{field: 900, scored: 1000}))  # 90.0 %

    assert bl.gate(baseline, _counts(**{field: 896, scored: 1000})) == []  # -0.4 pp
    assert bl.gate(baseline, _counts(**{field: 895, scored: 1000})) == []  # -0.5 pp: the edge
    found = bl.gate(baseline, _counts(**{field: 894, scored: 1000}))  # -0.6 pp
    assert [r.metric for r in found] == [metric]
    assert found[0].baseline == Fraction(9, 10)
    assert found[0].current == Fraction(894, 1000)


def test_a_document_type_drop_fails() -> None:
    baseline = _baseline(_counts(document_type_correct=10, document_type_scored=10))
    found = bl.gate(baseline, _counts(document_type_correct=9, document_type_scored=10))
    assert [r.metric for r in found] == ["document_type_accuracy"]


def test_a_line_f1_drop_fails() -> None:
    baseline = _baseline()  # F1 = 380 / 394
    worse = _counts(lines_matched=185, lines_extra=4)  # F1 = 370 / 389
    assert [r.metric for r in bl.gate(baseline, worse)] == ["line_f1"]


def test_one_more_invented_value_fails() -> None:
    found = bl.gate(_baseline(), _counts(invented=4))
    assert [(r.metric, r.baseline, r.current) for r in found] == [("invented", 3, 4)]
    assert bl.gate(_baseline(), _counts(invented=2)) == []


def test_one_more_extra_line_fails_even_though_f1_barely_moves() -> None:
    # Q-PR7-2: a hallucinated line moves F1 by ~0.25 pp here, under the tolerance.
    current = _counts(lines_extra=5)
    assert current.line_f1() is not None
    before = _counts().line_f1()
    assert before is not None
    after = current.line_f1()
    assert after is not None and before - after < bl.TOLERANCE

    found = bl.gate(_baseline(), current)

    assert [r.metric for r in found] == ["extra_lines"]


@pytest.mark.parametrize("known_gap", [0, 2, 9])
def test_known_gap_lines_never_change_the_gate(known_gap: int) -> None:
    assert bl.gate(_baseline(), _counts(lines_known_gap=known_gap)) == []
    worse = _counts(lines_known_gap=known_gap, invented=4)
    assert [r.metric for r in bl.gate(_baseline(), worse)] == ["invented"]


def test_better_numbers_always_pass() -> None:
    better = _counts(header_correct=1000, line_correct=2000, invented=0, lines_extra=0)
    assert bl.gate(_baseline(), better) == []


def test_a_metric_without_a_denominator_is_skipped() -> None:
    baseline = _baseline(_counts(header_correct=0, header_scored=0))
    assert bl.gate(baseline, _counts(header_correct=0, header_scored=0)) == []


def test_an_oversized_baseline_is_unusable_and_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "baseline.json"
    bl.write(path, _baseline())
    monkeypatch.setattr(bl, "MAX_BASELINE_BYTES", path.stat().st_size - 1)
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_k: pytest.fail("whole-file read"))
    monkeypatch.setattr(Path, "read_bytes", lambda *_a, **_k: pytest.fail("whole-file read"))

    with pytest.raises(bl.BaselineError, match="too large"):
        bl.load(path)
    monkeypatch.setattr(bl, "MAX_BASELINE_BYTES", path.stat().st_size)
    assert bl.load(path) == _baseline()


def test_a_baseline_that_vanishes_is_unusable_without_its_path(tmp_path: Path) -> None:
    path = tmp_path / "SECRET-FOLDER" / "baseline.json"
    with pytest.raises(bl.BaselineError) as caught:
        bl.load(path)
    assert "SECRET-FOLDER" not in str(caught.value)
    assert caught.value.__cause__ is None


def test_the_baseline_f1_leaves_known_gap_lines_out() -> None:
    # B8: the stored F1 is the gated one, like Counts.line_f1().
    lines = bl.LineCounts(expected=10, matched=10, extra=0, known_gap=5)
    assert lines.f1 == 1
    assert bl.LineCounts(expected=10, matched=8, extra=2, known_gap=9).f1 == Fraction(16, 20)
