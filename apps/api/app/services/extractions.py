"""Stored extraction JSON (M1 PR 14 plan D7; M1-SHEET-STORE storage part).

`warnings` = [{code, path, details}], `details` holding WarningDetails' fields (or null);
`sources` = [{path, row, column}]; `validation_errors` = [{path, type, message}] (already
sanitized, ADR 0010). Each serializer has its inverse, so a stored extraction reads back to
the same typed values (round-trip tested over every warning code).
"""

import json
from collections.abc import Sequence
from typing import Any, Final, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.extraction.extract import ValueSource
from app.extraction.grounding import ExtractionWarning, WarningCode, WarningDetails
from app.llm.types import ValidationIssue
from app.messages import document_error_message
from app.schemas.extractions import DocumentExtraction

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


# ===== the API read (Q-PR14-7): under the caller's RLS =====
# The document must be visible too (another member's pending upload is hidden by
# documents_select_member). The succeeded extraction first, else the newest. Only the
# columns `authenticated` may select (OD23): no raw_output, cost or tokens.
_SELECT_FOR_DOCUMENT: Final = text(
    "select e.id, e.status, e.error_code, e.schema_version, e.prompt_version, e.model,"
    " e.parsed, e.warnings, e.sources, e.grounding_checked, e.created_at, e.finished_at"
    " from public.extractions e"
    " join public.documents d on d.org_id = e.org_id and d.id = e.document_id"
    " where e.org_id = :org_id and e.document_id = :document_id"
    " order by (e.status = 'succeeded') desc, e.created_at desc, e.id desc"
    " limit 1"
)


class StoredExtractionInvalidError(Exception):
    """A stored value that doesn't read back as its schema: a 500, never shown."""


async def fetch_for_document(
    session: AsyncSession, org_id: UUID, document_id: UUID
) -> DocumentExtraction | None:
    row = (
        await session.execute(_SELECT_FOR_DOCUMENT, {"org_id": org_id, "document_id": document_id})
    ).one_or_none()
    if row is None:
        return None
    values = dict(row._mapping)
    for key in ("parsed", "warnings", "sources"):
        if isinstance(values[key], str):  # jsonb without a driver codec
            values[key] = json.loads(values[key])
    values["error_message"] = document_error_message(values["error_code"])
    values["warnings"] = values["warnings"] or []
    values["sources"] = values["sources"] or []
    try:
        return DocumentExtraction.model_validate(values)
    except ValidationError:
        raise StoredExtractionInvalidError from None
