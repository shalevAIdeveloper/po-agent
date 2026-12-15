"""The worker's extraction SQL (M1 PR 14 plan D4, D5, D6, D7; ADR 0014).

Two kinds of statements:
- short-transaction SQL for `calls.py` and the step, each run inside `queue.fenced()` or a
  scoped read (never during I/O);
- `HookStatement`s for the hooks that end a run, built here at import time
  (M1-EXTRA-COMMIT): `succeeded_hook` (extraction `succeeded` + document `extracted`),
  `failed_details_hook` (a failed result's raw output, errors, warnings and sums; the queue
  then sets the status), `already_extracted_hook` (idempotency, ADR 0013).

Sums (latency, tokens, cost) are computed in SQL from the extraction's own `llm_calls` rows:
one source of truth, so nothing is double-counted. `cost_usd` is null if any call's is.
Every hook statement must change exactly one row, else the hook raises and the run ends
`internal_error` (the queue rolls the hook back to its savepoint).
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text

from app.extraction.extract import ExtractionResult, ValueSource
from app.extraction.grounding import ExtractionWarning
from app.extraction.schema import SCHEMA_VERSION
from app.llm.types import ValidationIssue
from app.services.extractions import sources_json, validation_errors_json, warnings_json
from app.worker.hook import HookSession, HookStatement, hook_statement
from app.worker.queue import Claim, Extra

# ===== short transactions =====
DOCUMENT_READ = text(
    "select d.storage_path, d.sha256, d.mime, d.status from public.documents d"
    " where d.org_id = :org and d.id = :doc"
)
SUCCEEDED_EXISTS = text(
    "select e.id from public.extractions e"
    " where e.org_id = :org and e.document_id = :doc and e.status = 'succeeded'"
)
INSERT_EXTRACTION = text(
    "insert into public.extractions (org_id, document_id, job_id, status, parse_path)"
    " values (:org, :doc, :job, 'running', :parse_path) returning id"
)
SET_PAGE_COUNT = text(
    "update public.documents d set page_count = :pages, updated_at = pg_catalog.now()"
    " where d.org_id = :org and d.id = :doc and d.status = 'extracting'"
)
# ADR 0014: the org's calls since UTC midnight (DB clock); fenced and transport-error rows
# count. Each call: its cost (its reserve if unpriced) plus a reserve per SDK retry.
SPENT_TODAY = text(
    "select coalesce(sum(coalesce(c.cost_usd, c.reserve_usd)"
    " + c.retries_taken * c.reserve_usd), 0) as spent"
    " from public.llm_calls c where c.org_id = :org"
    " and c.created_at >= (pg_catalog.date_trunc('day', pg_catalog.now() at time zone 'UTC')"
    " at time zone 'UTC')"
)
INSERT_LLM_CALL = text(
    "insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model,"
    " prompt_version, prompt_sha256, outcome, error_code, stop_reason, latency_ms,"
    " input_tokens, output_tokens, retries_taken, cost_usd, reserve_usd, fenced,"
    " provider_request_id, raw_output, validation_error_count)"
    " values (:org, :extraction, :purpose, :attempt, :provider, :model, :prompt_version,"
    " :prompt_sha256, :outcome, :error_code, :stop_reason, :latency_ms, :input_tokens,"
    " :output_tokens, :retries_taken, :cost_usd, :reserve_usd, :fenced,"
    " :provider_request_id, :raw_output, :validation_error_count)"
)

# ===== hook statements =====
_SUMS = (
    " from (select sum(c.latency_ms) as latency_ms, sum(c.input_tokens) as input_tokens,"
    " sum(c.output_tokens) as output_tokens,"
    " case when pg_catalog.bool_or(c.cost_usd is null) then null else sum(c.cost_usd) end"
    " as cost_usd from public.llm_calls c"
    " where c.org_id = :org and c.extraction_id = :extraction) s"
)
HOOK_EXTRACTION_SUCCEEDED: Final[HookStatement] = hook_statement(
    "update public.extractions e set status = 'succeeded', model = :model,"  # noqa: S608 - constants only (_SUMS)
    " schema_version = :schema_version, prompt_version = :prompt_version,"
    " prompt_sha256 = :prompt_sha256, raw_output = :raw_output,"
    " parsed = cast(:parsed as jsonb), validation_errors = null,"
    " warnings = cast(:warnings as jsonb), sources = cast(:sources as jsonb),"
    " grounding_checked = :grounding_checked, latency_ms = s.latency_ms,"
    " input_tokens = s.input_tokens, output_tokens = s.output_tokens,"
    " cost_usd = s.cost_usd, finished_at = pg_catalog.now(), updated_at = pg_catalog.now()"
    f"{_SUMS}"
    " where e.org_id = :org and e.id = :extraction and e.job_id = :job"
    " and e.status = 'running'"
)
HOOK_EXTRACTION_FAILED_DETAILS: Final[HookStatement] = hook_statement(
    "update public.extractions e set model = :model, schema_version = :schema_version,"  # noqa: S608 - constants only (_SUMS)
    " prompt_version = :prompt_version, prompt_sha256 = :prompt_sha256,"
    " raw_output = :raw_output, validation_errors = cast(:validation_errors as jsonb),"
    " warnings = cast(:warnings as jsonb), sources = cast(:sources as jsonb),"
    " grounding_checked = :grounding_checked, latency_ms = s.latency_ms,"
    " input_tokens = s.input_tokens, output_tokens = s.output_tokens,"
    " cost_usd = s.cost_usd, updated_at = pg_catalog.now()"
    f"{_SUMS}"
    " where e.org_id = :org and e.id = :extraction and e.job_id = :job"
    " and e.status = 'running'"
)
HOOK_DOCUMENT_EXTRACTED: Final[HookStatement] = hook_statement(
    "update public.documents d set status = 'extracted', error_code = null,"
    " updated_at = pg_catalog.now()"
    " where d.org_id = :org and d.id = :doc and d.status = 'extracting'"
)

# The document transitions the worker writes (criterion 11): queue.py's _DOC_START,
# _DOC_FAILED, _DOC_DEFERRED and this module's HOOK_DOCUMENT_EXTRACTED. Compared with the
# po_worker pairs of documents_status_guard by tests/worker/test_extraction_store.py.
WORKER_DOCUMENT_TRANSITIONS: Final = frozenset(
    {
        ("received", "extracting"),
        ("extracting", "extracted"),
        ("received", "failed"),
        ("extracting", "failed"),
    }
)
WORKER_EXTRACTION_TRANSITIONS: Final = frozenset({("running", "succeeded"), ("running", "failed")})


class HookRowCountError(Exception):
    """A hook statement changed no row or more than one: the run ends internal_error."""


@dataclass(frozen=True)
class RunRecord:
    """What a run's end writes, besides the sums from llm_calls."""

    extraction_id: UUID
    model: str | None
    prompt_version: str | None
    prompt_sha256: str | None
    raw_output: str | None
    parsed: dict[str, Any] | None
    validation_errors: Sequence[ValidationIssue]
    warnings: Sequence[ExtractionWarning]
    sources: Sequence[ValueSource]
    grounding_checked: bool | None


def run_record(result: ExtractionResult, extraction_id: UUID) -> RunRecord:
    """The final call's raw output and validation errors; the parsed extraction as JSON
    (Decimals as strings, `model_dump(mode="json")`)."""
    last = result.calls[-1].result if result.calls else None
    return RunRecord(
        extraction_id=extraction_id,
        model=last.model if last else None,
        prompt_version=result.prompt_version,
        prompt_sha256=result.prompt_sha256,
        raw_output=last.raw_output if last else None,
        parsed=result.extraction.model_dump(mode="json") if result.extraction else None,
        validation_errors=last.validation_errors if last else (),
        warnings=result.warnings,
        sources=result.sources,
        grounding_checked=result.grounding_checked,
    )


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _common(record: RunRecord, claim: Claim) -> dict[str, object]:
    return {
        "org": claim.org_id,
        "job": claim.job_id,
        "extraction": record.extraction_id,
        "model": record.model,
        "schema_version": SCHEMA_VERSION,
        "prompt_version": record.prompt_version,
        "prompt_sha256": record.prompt_sha256,
        "raw_output": record.raw_output,
        "warnings": _json(warnings_json(record.warnings)),
        "sources": _json(sources_json(record.sources)),
        "grounding_checked": record.grounding_checked,
    }


def _doc_ids(claim: Claim) -> dict[str, object]:
    return {"org": claim.org_id, "doc": claim.document_id}


async def _one(session: HookSession, statement: HookStatement, params: dict[str, object]) -> None:
    if (await session.execute(statement, params)).rowcount != 1:
        raise HookRowCountError


def succeeded_hook(record: RunRecord, claim: Claim) -> Extra:
    if record.parsed is None:
        raise ValueError("a succeeded run has a parsed extraction")

    async def hook(session: HookSession) -> None:
        await _one(
            session,
            HOOK_EXTRACTION_SUCCEEDED,
            {**_common(record, claim), "parsed": _json(record.parsed)},
        )
        await _one(session, HOOK_DOCUMENT_EXTRACTED, _doc_ids(claim))

    return hook


def failed_details_hook(record: RunRecord, claim: Claim) -> Extra:
    async def hook(session: HookSession) -> None:
        await _one(
            session,
            HOOK_EXTRACTION_FAILED_DETAILS,
            {
                **_common(record, claim),
                "validation_errors": _json(validation_errors_json(record.validation_errors)),
            },
        )

    return hook


def already_extracted_hook(claim: Claim) -> Extra:
    async def hook(session: HookSession) -> None:
        await _one(session, HOOK_DOCUMENT_EXTRACTED, _doc_ids(claim))

    return hook


def spent_value(row: Any) -> Decimal:
    return Decimal(row.spent)
