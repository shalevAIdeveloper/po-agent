"""Stored extraction JSON (M1 PR 14 plan D7; M1-SHEET-STORE storage part).

`warnings` = [{code, path, details}], `details` holding WarningDetails' fields (or null);
`sources` = [{path, row, column}]; `validation_errors` = [{path, type, message}] (already
sanitized, ADR 0010). Each serializer has its inverse, so a stored extraction reads back to
the same typed values (round-trip tested over every warning code).
"""

from collections.abc import Sequence
from typing import Any, cast

from app.extraction.extract import ValueSource
from app.extraction.grounding import ExtractionWarning, WarningCode, WarningDetails
from app.llm.types import ValidationIssue

JsonList = list[dict[str, Any]]


def _details_json(details: WarningDetails | None) -> dict[str, Any] | None:
    if details is None:
        return None
    return {
        "names": list(details.names),
        "rows": list(details.rows),
        "texts": list(details.texts),
        "hidden_rows": details.hidden_rows,
        "hidden_columns": details.hidden_columns,
        "count": details.count,
    }


def warnings_json(warnings: Sequence[ExtractionWarning]) -> JsonList:
    return [{"code": w.code, "path": w.path, "details": _details_json(w.details)} for w in warnings]


def warnings_from_json(data: JsonList) -> tuple[ExtractionWarning, ...]:
    found: list[ExtractionWarning] = []
    for item in data:
        raw = item["details"]
        details = (
            None
            if raw is None
            else WarningDetails(
                names=tuple(raw["names"]),
                rows=tuple(raw["rows"]),
                texts=tuple(raw["texts"]),
                hidden_rows=raw["hidden_rows"],
                hidden_columns=raw["hidden_columns"],
                count=raw["count"],
            )
        )
        found.append(
            ExtractionWarning(
                code=cast(WarningCode, item["code"]), path=item["path"], details=details
            )
        )
    return tuple(found)


def sources_json(sources: Sequence[ValueSource]) -> JsonList:
    return [{"path": s.path, "row": s.row, "column": s.column} for s in sources]


def sources_from_json(data: JsonList) -> tuple[ValueSource, ...]:
    return tuple(ValueSource(path=s["path"], row=s["row"], column=s["column"]) for s in data)


def validation_errors_json(issues: Sequence[ValidationIssue]) -> JsonList:
    return [{"path": i.path, "type": i.type, "message": i.message} for i in issues]
