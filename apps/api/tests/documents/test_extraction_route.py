"""GET /documents/{id}/extraction (M1 PR 14 criterion 12, Q-PR14-7, Q-PR14-8; OD23; D2a).

The real route and SQL layer over the fake transaction runner of test_routes.py.
RLS itself runs in tests/integration/test_extraction_api.py.
"""

import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from app.messages import document_error_message
from app.schemas.documents import Document
from app.schemas.extractions import DocumentExtraction
from tests.documents.test_routes import (  # _memberships: the autouse membership stub
    OTHER_ORG,
    Api,
    _current,
    _memberships,  # noqa: F401
    auth,
)
from tests.documents.test_service import DOC, FakeResult, FakeRow, FakeSession, document_row
from tests.extraction.test_extract import output

EXTRACTION = UUID("55555555-5555-4555-8555-555555555555")
NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
FORBIDDEN = {
    "raw_output",
    "cost_usd",
    "input_tokens",
    "output_tokens",
    "validation_errors",
    "prompt_sha256",
    "parse_path",
    "latency_ms",
}


def extraction_row(**overrides: Any) -> FakeRow:
    values: dict[str, Any] = {
        "id": EXTRACTION,
        "status": "succeeded",
        "error_code": None,
        "schema_version": "po_extraction.v1",
        "prompt_version": "extract_po/v2",
        "model": "claude-sonnet-5-5",
        "parsed": json.loads(output()),
        "warnings": [
            {
                "code": "rows_skipped",
                "path": None,
                "details": {
                    "names": [],
                    "rows": [3],
                    "texts": ["Subtotal"],
                    "hidden_rows": None,
                    "hidden_columns": None,
                    "count": None,
                },
            }
        ],
        "sources": [{"path": "customer_po_number", "row": 2, "column": "B"}],
        "grounding_checked": True,
        "created_at": NOW,
        "finished_at": NOW,
    }
    values.update(overrides)
    return FakeRow(**values)


class Session(FakeSession):
    def __init__(self, extraction: FakeRow | None) -> None:
        super().__init__(FakeRow(), FakeRow(), document_row("extracted"))
        self.extraction = extraction

    async def execute(self, statement: object, params: dict[str, object]) -> FakeResult:
        sql = str(statement)
        if "from public.extractions e" in sql:
            self.sent.append((sql, params))
            return FakeResult([self.extraction] if self.extraction is not None else [])
        return await super().execute(statement, params)


async def _get(extraction: FakeRow | None, *, doc_visible: bool = True, **headers: str) -> Any:
    api = Api()
    session = Session(extraction)
    if not doc_visible:
        session.doc = None
    api.transactions.session = session
    _current["memberships"] = api.memberships
    async with api.client() as client:
        response = await client.get(f"/documents/{DOC}/extraction", headers={**auth(), **headers})
    return response, session, api


async def test_200_with_the_typed_extraction() -> None:
    response, session, _api = await _get(extraction_row())

    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(EXTRACTION) and body["status"] == "succeeded"
    assert body["parsed"]["header"]["customer_po_number"] == "4500012345"
    assert body["warnings"][0]["details"]["rows"] == [3]
    assert body["sources"] == [{"path": "customer_po_number", "row": 2, "column": "B"}]
    assert body["error_message"] is None
    assert not FORBIDDEN & set(body)
    _sql, params = session.sent[-1]
    assert params["document_id"] == DOC


def test_the_query_prefers_succeeded_then_newest_and_needs_a_visible_document() -> None:
    from app.services.extractions import _SELECT_FOR_DOCUMENT

    sql = _SELECT_FOR_DOCUMENT.text
    assert "order by (e.status = 'succeeded') desc, e.created_at desc, e.id desc" in sql
    assert "limit 1" in sql
    assert "join public.documents d on d.org_id = e.org_id and d.id = e.document_id" in sql
    selected = sql.split(" from ")[0]
    assert not any(column in selected for column in FORBIDDEN)


async def test_a_failed_extraction_carries_its_sentence() -> None:
    response, _session, _api = await _get(
        extraction_row(status="failed", error_code="llm_timeout", parsed=None, finished_at=NOW)
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["error_code"]) == ("failed", "llm_timeout")
    assert body["error_message"] == document_error_message("llm_timeout")
    assert body["parsed"] is None


async def test_jsonb_as_text_reads_back_too() -> None:
    row = extraction_row()
    row = extraction_row(
        parsed=json.dumps(row.parsed), warnings=json.dumps(row.warnings), sources="[]"
    )
    response, _session, _api = await _get(row)
    assert response.status_code == 200 and response.json()["sources"] == []


async def test_no_extraction_is_404_extraction_not_found() -> None:
    response, _session, _api = await _get(None)
    assert response.status_code == 404
    assert response.json() == {"detail": "extraction_not_found"}


async def test_an_invisible_document_is_404_document_not_found_without_reading() -> None:
    response, session, _api = await _get(extraction_row(), doc_visible=False)
    assert response.status_code == 404
    assert response.json() == {"detail": "document_not_found"}
    assert not any("public.extractions" in sql for sql, _ in session.sent)


async def test_another_org_is_404_with_no_transaction() -> None:
    response, _session, api = await _get(extraction_row(), **{"X-Org-Id": str(OTHER_ORG)})
    assert response.status_code == 404
    assert api.transactions.count == 0


async def test_a_stored_value_that_does_not_validate_is_500() -> None:
    response, _session, _api = await _get(extraction_row(parsed={"schema_version": "nope"}))
    assert response.status_code == 500
    assert response.json() == {"detail": "internal_error"}


@pytest.mark.parametrize("role", ["reviewer", "admin", "owner"])
async def test_any_member_role_may_read(role: str) -> None:
    api = Api(role=role)
    api.transactions.session = Session(extraction_row())
    _current["memberships"] = api.memberships
    async with api.client() as client:
        response = await client.get(f"/documents/{DOC}/extraction", headers=auth())
    assert response.status_code == 200


# ===== the schemas (OD23, D2a, Q-PR14-8) =====
def test_the_extraction_schema_has_no_raw_output_cost_tokens_or_parse_path() -> None:
    assert not FORBIDDEN & set(DocumentExtraction.model_fields)
    schema = json.dumps(DocumentExtraction.model_json_schema())
    for name in FORBIDDEN:
        assert f'"{name}"' not in schema


def test_a_document_carries_the_sentence_for_its_code() -> None:
    row = document_row("failed")
    values = {**row._mapping, "error_code": "source_mismatch", "error_message": "ignored"}
    document = Document.model_validate(values)
    assert document.error_message == document_error_message("source_mismatch")
    assert Document.model_validate({**values, "error_code": None}).error_message is None
