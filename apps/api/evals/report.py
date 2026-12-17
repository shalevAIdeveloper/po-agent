"""The eval report: a console summary and two files (M1 PR 7, ADR 0015, Q-PR7-10).

- **Console** (stdout): the metrics, per tag and the gate result. Counts and rates only:
  no field value, no case name (public or private), no warning detail.
- **Per warning code** (files only): matched / missing / unexpected over every case,
  codes and counts only (`warnings_by_code`), so each check's hits and false alarms
  are visible at a glance (docs/plans/m1-extraction-checks.md D7).
- **Files** `evals/reports/<utc>-extract_po-v<N>-<model>.json|md` (gitignored; a live
  run's is `<utc>-live-extract_po-v<N>-<model>`, M1 PR 8; `v<N>` is the run's own
  extract_po version, prompt v2 T5): every case
  with its outcome per field path, its line alignment and its warnings diff. Expected and
  predicted values appear only for public (synthetic) cases, for prompt work in PR 9. A
  private case is `private-<n>`, with its counts and per-path outcomes only.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from evals.scoring import (
    SCORING_VERSION,
    CaseScore,
    Counts,
    RunScore,
    WarningKey,
    field_precision,
    field_recall,
)

if TYPE_CHECKING:
    from evals.baseline import Difference, Regression

REPORT_VERSION: Final = 1
_EXTRACT_PROMPT_PREFIX: Final = "extract_po/"
_UNSAFE_FILENAME: Final = re.compile(r"[^a-z0-9._-]")


@dataclass(frozen=True, slots=True)
class RunInfo:
    created_at: datetime
    extraction_model: str
    mapping_model: str
    prompts: dict[str, str]  # prompt_version -> sha256
    fixture_set_sha256: str
    gated: bool  # --fail-on-regression
    regressions: tuple[Regression, ...] = ()
    # OD3: where baseline.json is not this replay's (checked after the regressions).
    differences: tuple[Difference, ...] = ()
    mode: Literal["replay", "live"] = "replay"
    # Live only: (spent, cap) in USD; the spend counts a failed call at its reserve.
    budget: tuple[Decimal, Decimal] | None = None


def percent(value: Fraction | None) -> str:
    return "n/a" if value is None else f"{float(value * 100):.2f} %"


def _rate(numerator: int, denominator: int, value: Fraction | None) -> str:
    return f"{percent(value):>9}  ({numerator} / {denominator})"


def _gate_line(info: RunInfo) -> str:
    if not info.gated:
        return "gate: not run (no --fail-on-regression)"
    if info.regressions:
        return "gate: FAILED: " + ", ".join(r.metric for r in info.regressions)
    if info.differences:
        paths = ", ".join(d.path for d in info.differences)
        return "gate: FAILED: baseline differs from the replay: " + paths
    return "gate: passed"


def summary(run: RunScore, info: RunInfo) -> str:
    """The console summary. Counts and rates only (no values, no case names)."""
    t = run.totals
    private = sum(1 for c in run.cases if c.private)
    lines = [
        f"evals: {t.cases} case(s) scored ({private} private), {t.failed} failed extraction(s)",
        f"  header accuracy          {_rate(t.header_correct, t.header_scored, t.header_accuracy)}",
        f"  line field accuracy      {_rate(t.line_correct, t.line_scored, t.line_field_accuracy)}",
        f"  line F1 (gated)          {percent(t.line_f1()):>9}",
        f"  line precision / recall  {percent(t.line_precision()):>9} / {percent(t.line_recall)}",
        f"  line F1 with known gaps  {percent(t.line_f1(with_known_gap=True)):>9}",
        "  document_type accuracy   "
        + _rate(t.document_type_correct, t.document_type_scored, t.document_type_accuracy),
        f"  invented values          {_rate(t.invented, t.null_truth, t.invented_rate)}",
        f"  correct nulls            {_rate(t.correct_null, t.null_truth, t.correct_null_rate)}",
        f"  extra lines              {t.lines_extra:>9}",
        f"  known-gap lines          {t.lines_known_gap:>9}  (reported, never gated)",
        "  raw_text grounded        "
        + _rate(t.raw_text_grounded, t.raw_text_checked, t.raw_text_grounded_rate),
        f"  warnings                 {t.warnings_matched} matched, {t.warnings_missing} missing,"
        f" {t.warnings_unexpected} unexpected",
        f"  input warnings           {t.input_warnings_matched} matched,"
        f" {t.input_warnings_missing} missing, {t.input_warnings_unexpected} unexpected",
        f"  calls                    {t.calls} ({t.calls_unpriced} unpriced),"
        f" {t.latency_ms} ms, ${t.cost_usd}",
        "  per tag: cases | header | line fields | line F1 | doc type | invented | extra | gap",
    ]
    width = max((len(tag) for tag in run.by_tag), default=0)
    for tag, c in run.by_tag.items():
        lines.append(
            f"    {tag:<{width}}  {c.cases:>3} | {percent(c.header_accuracy):>9}"
            f" | {percent(c.line_field_accuracy):>9} | {percent(c.line_f1()):>9}"
            f" | {percent(c.document_type_accuracy):>9} | {c.invented:>3}"
            f" | {c.lines_extra:>3} | {c.lines_known_gap:>3}"
        )
    if info.budget is not None:
        spent, cap = info.budget
        lines.append(f"live budget: ${spent} spent of the ${cap} cap")
    lines.append(_gate_line(info))
    return "\n".join(lines) + "\n"


# --- files ---------------------------------------------------------------------------------


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, date):
        return value.isoformat()
    return value


def _fraction(value: Fraction | None) -> str | None:
    return None if value is None else f"{float(value):.6f}"


def _counts(c: Counts) -> dict[str, Any]:
    data = {k: _json_value(v) for k, v in asdict(c).items()}
    data["rates"] = {
        "header_accuracy": _fraction(c.header_accuracy),
        "line_field_accuracy": _fraction(c.line_field_accuracy),
        "line_f1": _fraction(c.line_f1()),
        "line_f1_with_known_gap": _fraction(c.line_f1(with_known_gap=True)),
        "line_precision": _fraction(c.line_precision()),
        "line_recall": _fraction(c.line_recall),
        "document_type_accuracy": _fraction(c.document_type_accuracy),
        "invented_rate": _fraction(c.invented_rate),
        "correct_null_rate": _fraction(c.correct_null_rate),
        "raw_text_grounded_rate": _fraction(c.raw_text_grounded_rate),
    }
    return data


def _warning(key: WarningKey) -> dict[str, Any]:
    code, path, details = key
    if details is None:
        return {"code": code, "path": path, "details": None}
    names, rows, texts, hidden_rows, hidden_columns, count = details
    return {
        "code": code,
        "path": path,
        "details": {
            "names": list(names),
            "rows": list(rows),
            "texts": list(texts),
            "hidden_rows": hidden_rows,
            "hidden_columns": hidden_columns,
            "count": count,
        },
    }


def _case(case: CaseScore, label: str) -> dict[str, Any]:
    data: dict[str, Any] = {
        "case": label,
        "private": case.private,
        "tags": list(case.tags),
        "status": case.status,
        "error_code": case.error_code,
        "counts": _counts(case.counts),
        "alignment": {
            "pairs": [list(p) for p in case.alignment.pairs],
            "missed": list(case.alignment.missed),
            "extra": list(case.alignment.extra),
            "known_gap": list(case.alignment.known_gap),
        },
    }
    if case.private:
        # Outcome only (Q-PR7-10): no value, no warning detail, no input warning name.
        data["fields"] = [{"path": f.path, "outcome": f.outcome} for f in case.fields]
        return data
    data["fields"] = [
        {
            "path": f.path,
            "outcome": f.outcome,
            "expected": _json_value(f.expected),
            "predicted": _json_value(f.predicted),
        }
        for f in case.fields
    ]
    data["warnings"] = {
        "matched": case.warnings.matched,
        "missing": [_warning(w) for w in case.warnings.missing],
        "unexpected": [_warning(w) for w in case.warnings.unexpected],
    }
    data["input_warnings"] = {
        "matched": case.input_warnings.matched,
        "missing": list(case.input_warnings.missing),
        "unexpected": list(case.input_warnings.unexpected),
    }
    return data


def warnings_by_code(run: RunScore) -> dict[str, dict[str, int]]:
    """Per warning code, sorted: how many the metas expected and the run gave (matched),
    expected only (missing), given only (unexpected). Codes and counts only, so private
    cases count too (Q-PR7-10). Never in `Counts` or the baseline."""
    table: dict[str, dict[str, int]] = {}

    def add(keys: tuple[WarningKey, ...], column: str) -> None:
        for code, _path, _details in keys:
            row = table.setdefault(code, {"matched": 0, "missing": 0, "unexpected": 0})
            row[column] += 1

    for case in run.cases:
        add(case.warnings.matched_items, "matched")
        add(case.warnings.missing, "missing")
        add(case.warnings.unexpected, "unexpected")
    return dict(sorted(table.items()))


def labels(cases: tuple[CaseScore, ...]) -> list[str]:
    """Public cases by name, private ones `private-<n>` in run order."""
    out = []
    n = 0
    for case in cases:
        if case.private:
            n += 1
            out.append(f"private-{n}")
        else:
            out.append(case.name)
    return out


def to_json(run: RunScore, info: RunInfo) -> dict[str, Any]:
    return {
        "report_version": REPORT_VERSION,
        "created_at": info.created_at.isoformat().replace("+00:00", "Z"),
        "mode": info.mode,
        "budget": None
        if info.budget is None
        else {"spent_usd": format(info.budget[0], "f"), "cap_usd": format(info.budget[1], "f")},
        "scoring_version": SCORING_VERSION,
        "models": {"extraction": info.extraction_model, "mapping": info.mapping_model},
        "prompts": info.prompts,
        "fixture_set_sha256": info.fixture_set_sha256,
        "gate": {
            "run": info.gated,
            "regressions": [
                {"metric": r.metric, "baseline": str(r.baseline), "current": str(r.current)}
                for r in info.regressions
            ],
            "differences": [
                {"path": d.path, "baseline": d.baseline, "current": d.current}
                for d in info.differences
            ],
        },
        "totals": _counts(run.totals),
        "by_tag": {tag: _counts(c) for tag, c in run.by_tag.items()},
        "warnings_by_code": warnings_by_code(run),
        "by_field": {
            name: {
                **outcomes,
                "precision": _fraction(field_precision(outcomes)),
                "recall": _fraction(field_recall(outcomes)),
            }
            for name, outcomes in run.by_field.items()
        },
        "cases": [_case(c, label) for c, label in zip(run.cases, labels(run.cases), strict=True)],
    }


def _md_cell(value: object) -> str:
    text = json.dumps(_json_value(value), ensure_ascii=False)
    return "`" + text.replace("`", "'").replace("|", "\\|") + "`"


def to_markdown(run: RunScore, info: RunInfo) -> str:
    out = [
        f"# Eval report {info.created_at.isoformat()} ({info.mode})",
        "",
        f"extract_po model `{info.extraction_model}`, map_columns model `{info.mapping_model}`",
        "",
        "```",
        summary(run, info).rstrip("\n"),
        "```",
        "",
        "| warning code | matched | missing | unexpected |",
        "|---|---|---|---|",
        *(
            f"| {code} | {row['matched']} | {row['missing']} | {row['unexpected']} |"
            for code, row in warnings_by_code(run).items()
        ),
        "",
        "| case | status | header | line fields | lines matched / expected | extra | known gap"
        " | invented | warnings missing / unexpected |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    names = labels(run.cases)
    for case, label in zip(run.cases, names, strict=True):
        c = case.counts
        out.append(
            f"| {label} | {case.status} | {percent(c.header_accuracy)}"
            f" | {percent(c.line_field_accuracy)} | {c.lines_matched} / {c.lines_expected}"
            f" | {c.lines_extra} | {c.lines_known_gap} | {c.invented}"
            f" | {c.warnings_missing} / {c.warnings_unexpected} |"
        )
    for case, label in zip(run.cases, names, strict=True):
        wrong = [f for f in case.fields if f.outcome in ("wrong", "missed", "invented")]
        if not wrong:
            continue
        out += ["", f"## {label}", ""]
        for f in wrong:
            if case.private:
                out.append(f"- `{f.path}`: {f.outcome}")
            else:
                out.append(
                    f"- `{f.path}`: {f.outcome}, expected {_md_cell(f.expected)},"
                    f" got {_md_cell(f.predicted)}"
                )
    return "\n".join(out) + "\n"


def _extract_prompt(prompts: dict[str, str]) -> str:
    """The run's extract_po version as a file-name part (`extract_po-v2`), from the prompts
    it ran with; `extract_po-unknown` unless there is exactly one."""
    versions = [name for name in prompts if name.startswith(_EXTRACT_PROMPT_PREFIX)]
    if len(versions) != 1:
        return "extract_po-unknown"
    return _UNSAFE_FILENAME.sub("_", versions[0].replace("/", "-").lower())


def write(directory: Path, run: RunScore, info: RunInfo) -> tuple[Path, Path]:
    """`<utc>-extract_po-v<N>-<model>.json` and `.md` in `directory` (created if needed)."""
    directory.mkdir(parents=True, exist_ok=True)
    model = _UNSAFE_FILENAME.sub("_", info.extraction_model.lower())
    mode = "-live" if info.mode == "live" else ""
    prompt = _extract_prompt(info.prompts)
    stem = f"{info.created_at:%Y%m%dT%H%M%SZ}{mode}-{prompt}-{model}"
    json_path, md_path = directory / f"{stem}.json", directory / f"{stem}.md"
    text = json.dumps(to_json(run, info), indent=2, ensure_ascii=False) + "\n"
    json_path.write_text(text, encoding="utf-8", newline="\n")
    md_path.write_text(to_markdown(run, info), encoding="utf-8", newline="\n")
    return json_path, md_path
