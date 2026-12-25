"""The worker's extraction SQL and stored JSON (M1 PR 14 plan D5, D7; criteria 11, 15).

The statements themselves run on the real stack in test_extract_integration.py.
"""

import re
from pathlib import Path
from typing import Any, get_args
from uuid import uuid4

import pytest

from app.extraction.extract import ValueSource
from app.extraction.grounding import ExtractionWarning, WarningCode, WarningDetails
from app.llm.types import ValidationIssue
from app.services.extractions import (
    sources_from_json,
    sources_json,
    validation_errors_json,
    warnings_from_json,
    warnings_json,
)
from app.worker import extraction_store as store
from app.worker import queue
from app.worker.queue import Claim

MIGRATION = (
    Path(__file__).resolve().parents[4]
    / "supabase"
    / "migrations"
    / "20261208120404_documents_jobs_extractions.sql"
)
SHEET_DETAILS = {
    "other_sheets_ignored": WarningDetails(names=("Notes", "Archive")),
    "hidden_cells_ignored": WarningDetails(hidden_rows=2, hidden_columns=1),
    "formula_without_value": WarningDetails(count=3),
    "rows_skipped": WarningDetails(rows=(1, 4), texts=("Order form", "Total | 12")),
}


# ===== M1-SHEET-STORE: every warning code and sources round-trip =====
def test_one_warning_of_each_code_round_trips_with_its_details() -> None:
    warnings = tuple(
        ExtractionWarning(code=code, path=f"lines[0].{code}", details=SHEET_DETAILS.get(code))
        for code in get_args(WarningCode)
    )
    assert set(SHEET_DETAILS) < {w.code for w in warnings}

    stored = warnings_json(warnings)

    assert warnings_from_json(stored) == warnings
    assert stored[get_args(WarningCode).index("rows_skipped")]["details"] == {
        "names": [],
        "rows": [1, 4],
        "texts": ["Order form", "Total | 12"],
        "hidden_rows": None,
        "hidden_columns": None,
        "count": None,
    }


def test_sources_and_validation_errors_are_stored_as_flat_objects() -> None:
    sources = (ValueSource("customer_po_number", 2, "B"), ValueSource("lines[3].qty", 9, "AB"))
    assert sources_from_json(sources_json(sources)) == sources
    assert validation_errors_json(
        (ValidationIssue("lines[0].qty", "missing", "Field required"),)
    ) == [{"path": "lines[0].qty", "type": "missing", "message": "Field required"}]


# ===== criterion 11, static half: the worker's transitions = po_worker's =====
def _guard_pairs(function: str) -> set[tuple[str, str]]:
    sql = MIGRATION.read_text(encoding="utf-8")
    body = sql[sql.index(f"create function private.{function}()") :]
    worker = body[body.index("if current_user = 'po_worker' then") :]
    pairs = worker[worker.index("not in (") :]
    block = pairs[: pairs.index("then\n      raise exception 'status transition not allowed'")]
    return set(re.findall(r"\('(\w+)', '(\w+)'\)", block))


def _sql_pairs(sql: str, alias: str) -> set[tuple[str, str]]:
    new = re.search(r"set status = '(\w+)'", sql)
    if new is None:
        return set()
    old = re.search(rf"{alias}\.status (?:in \(([^)]*)\)|= '(\w+)')", sql)
    assert old is not None, sql
    olds = re.findall(r"'(\w+)'", old.group(1)) if old.group(1) else [old.group(2)]
    return {(o, new.group(1)) for o in olds if o != new.group(1)}


def test_the_document_transitions_the_worker_writes_are_exactly_po_workers() -> None:
    statements = [
        queue._DOC_START.text,
        queue._DOC_FAILED.text,
        queue._DOC_DEFERRED.text,
        store.HOOK_DOCUMENT_EXTRACTED.sql,
    ]
    written = set().union(*(_sql_pairs(sql, "d") for sql in statements))

    assert written == store.WORKER_DOCUMENT_TRANSITIONS == _guard_pairs("documents_status_guard")


def test_the_extraction_transitions_the_worker_writes_are_exactly_po_workers() -> None:
    statements = [queue._EXTRACTION_FAILED.text, store.HOOK_EXTRACTION_SUCCEEDED.sql]
    written = set().union(*(_sql_pairs(sql, "e") for sql in statements))

    assert written == store.WORKER_EXTRACTION_TRANSITIONS
    assert written == _guard_pairs("extractions_status_guard")


def test_failed_details_never_set_a_status() -> None:
    # The queue sets `failed` with the run's code (Q-PR14-5); the hook only adds details.
    assert "status =" not in store.HOOK_EXTRACTION_FAILED_DETAILS.sql.split(" where ")[0]


@pytest.mark.parametrize(
    "statement", [store.HOOK_EXTRACTION_SUCCEEDED, store.HOOK_EXTRACTION_FAILED_DETAILS]
)
def test_hook_writes_target_this_runs_running_extraction(statement: Any) -> None:
    assert statement.sql.endswith(
        " where e.org_id = :org and e.id = :extraction and e.job_id = :job and e.status = 'running'"
    )
    assert "c.org_id = :org and c.extraction_id = :extraction" in statement.sql


@pytest.mark.parametrize(
    "statement", [store.HOOK_EXTRACTION_SUCCEEDED, store.HOOK_EXTRACTION_FAILED_DETAILS]
)
def test_hook_sums_come_from_sql_over_the_runs_llm_calls(statement: Any) -> None:
    # One source of truth: every sum is the subquery's, never a value bound from Python.
    sql = statement.sql
    for column in ("latency_ms", "input_tokens", "output_tokens", "cost_usd"):
        assert f"{column} = s.{column}" in sql
        assert f":{column}" not in sql
    assert (
        "case when pg_catalog.bool_or(c.cost_usd is null) then null else sum(c.cost_usd) end" in sql
    )


def test_the_spend_sum_is_adr_0014s_formula_since_utc_midnight() -> None:
    sql = store.SPENT_TODAY.text
    assert "sum(coalesce(c.cost_usd, c.reserve_usd) + c.retries_taken * c.reserve_usd)" in sql
    assert "where c.org_id = :org" in sql
    assert "date_trunc('day', pg_catalog.now() at time zone 'UTC') at time zone 'UTC'" in sql
    assert "fenced" not in sql and "outcome" not in sql  # every row counts


# ===== hooks need exactly one row =====
class _Session:
    def __init__(self, rowcounts: list[int]) -> None:
        self.rowcounts = rowcounts
        self.calls: list[tuple[Any, dict[str, object]]] = []

    async def execute(self, statement: Any, params: dict[str, object]) -> Any:
        self.calls.append((statement, params))

        class _Result:
            rowcount = self.rowcounts.pop(0)

        return _Result()


def _claim() -> Claim:
    return Claim(uuid4(), uuid4(), uuid4(), "extract_document", uuid4(), "w")


def _record(**overrides: Any) -> store.RunRecord:
    values: dict[str, Any] = {
        "extraction_id": uuid4(),
        "model": "claude-sonnet-5-5",
        "prompt_version": "extract_po/v2",
        "prompt_sha256": "b" * 64,
        "raw_output": '{"x": 1}',
        "parsed": {"schema_version": "po_extraction.v1"},
        "validation_errors": (),
        "warnings": (),
        "sources": (),
        "grounding_checked": True,
    }
    values.update(overrides)
    return store.RunRecord(**values)


async def test_the_succeeded_hook_writes_the_extraction_then_the_document() -> None:
    claim, record = _claim(), _record()
    session = _Session([1, 1])

    await store.succeeded_hook(record, claim)(session)  # type: ignore[arg-type]

    (first, params), (second, doc_params) = session.calls
    assert (first, second) == (store.HOOK_EXTRACTION_SUCCEEDED, store.HOOK_DOCUMENT_EXTRACTED)
    assert params["extraction"] == record.extraction_id and params["job"] == claim.job_id
    assert params["schema_version"] == "po_extraction.v1"
    assert params["parsed"] == '{"schema_version": "po_extraction.v1"}'
    assert doc_params == {"org": claim.org_id, "doc": claim.document_id}


@pytest.mark.parametrize("rowcounts", [[0], [2], [1, 0]])
async def test_a_hook_statement_that_misses_its_row_raises(rowcounts: list[int]) -> None:
    with pytest.raises(store.HookRowCountError):
        await store.succeeded_hook(_record(), _claim())(_Session(rowcounts))  # type: ignore[arg-type]


async def test_the_failed_details_hook_stores_the_sanitized_errors() -> None:
    session = _Session([1])
    issues = (ValidationIssue("lines[0].qty", "missing", "Field required"),)

    await store.failed_details_hook(_record(parsed=None, validation_errors=issues), _claim())(  # type: ignore[arg-type]
        session
    )

    ((statement, params),) = session.calls
    assert statement is store.HOOK_EXTRACTION_FAILED_DETAILS
    assert params["validation_errors"] == (
        '[{"path": "lines[0].qty", "type": "missing", "message": "Field required"}]'
    )


def test_a_succeeded_run_needs_a_parsed_extraction() -> None:
    with pytest.raises(ValueError):
        store.succeeded_hook(_record(parsed=None), _claim())
