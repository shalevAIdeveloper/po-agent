"""The `extract_document` step (M1 PR 14 plan D6; ADR 0013, 0014).

No transaction is open except the short ones: the read below and `PersistingLLMClient`'s
(D4). Order: read (idempotency) → download and prove the original (D2) → parse in the
child process → keep or write the `parse.v1` record (D3) → extract with a fresh salt drawn
only after parsing (M1-SALT-WORKER) → an `Outcome` whose hook ends the run inside the
fenced write (D1, D5).

Document content never reaches a log: codes and ids only.
"""

import asyncio
from dataclasses import dataclass
from decimal import Decimal

import structlog
from sqlalchemy.ext.asyncio import AsyncEngine

from app.extraction.inputs.errors import InputError
from app.extraction.inputs.isolate import parse_isolated
from app.extraction.parse_record import (
    ParseRecordTooLargeError,
    build_parse_record,
    printed_page_count,
)
from app.extraction.pipeline import PipelineSettings, extract_parsed
from app.extraction.structured_call import ExtractionCallError
from app.llm.client import LLMClient
from app.worker import extraction_store as store
from app.worker.calls import PersistingLLMClient, SpendLimitError
from app.worker.db import scoped_to_org
from app.worker.errors import INTERNAL_ERROR, SPEND_LIMIT_REACHED, JobError
from app.worker.queue import Claim
from app.worker.steps.types import Outcome, Step
from app.worker.storage import WorkerStorage, parse_path

log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class ExtractDeps:
    """Built once in `__main__`, never per job."""

    storage: WorkerStorage
    llm: LLMClient
    pipeline: PipelineSettings
    limit_usd: Decimal
    max_retries: int


async def _read(engine: AsyncEngine, claim: Claim) -> tuple[str, str, bool]:
    async with engine.begin() as conn:
        await scoped_to_org(conn, claim.org_id)
        ids = {"org": claim.org_id, "doc": claim.document_id}
        document = (await conn.execute(store.DOCUMENT_READ, ids)).first()
        if document is None:
            raise JobError(INTERNAL_ERROR)
        done = (await conn.execute(store.SUCCEEDED_EXISTS, ids)).first() is not None
    return document.storage_path, document.sha256, done


async def _keep_or_write(deps: ExtractDeps, claim: Claim, record: bytes) -> None:
    """Kept only when byte-identical (canonical JSON): a record of the same file from an
    older parser would no longer be what this run's model reads (`sec` PR 14 L-4)."""
    ids = {"org_id": claim.org_id, "document_id": claim.document_id}
    stored = await deps.storage.get_parse_record(**ids)
    if stored == record:
        return
    await deps.storage.put_parse_record(**ids, data=record)


def make_extract_step(deps: ExtractDeps) -> Step:
    if deps.pipeline.document_salt is not None:
        # Production draws a fresh salt per extraction; a fixed one is for the evals only.
        raise ValueError("the worker never uses a fixed document salt")

    async def step(engine: AsyncEngine, claim: Claim) -> Outcome:
        storage_path, sha256, done = await _read(engine, claim)
        if done:
            return Outcome(extra=store.already_extracted_hook(claim))
        data = await deps.storage.download_original(
            org_id=claim.org_id,
            document_id=claim.document_id,
            storage_path=storage_path,
            sha256=sha256,
        )
        try:
            parsed = await asyncio.to_thread(parse_isolated, data)
        except InputError as error:
            return Outcome(code=error.code)
        try:
            record = build_parse_record(parsed, sha256)
        except ParseRecordTooLargeError:
            log.error("worker.parse_record_too_large", job_id=str(claim.job_id))
            return Outcome(code=INTERNAL_ERROR)
        await _keep_or_write(deps, claim, record)

        client = PersistingLLMClient(
            deps.llm,
            engine,
            claim,
            parse_path=parse_path(claim.org_id, claim.document_id),
            page_count=printed_page_count(parsed),
            limit_usd=deps.limit_usd,
            max_retries=deps.max_retries,
        )
        try:
            result = await extract_parsed(client, parsed, deps.pipeline)
        except SpendLimitError:
            return Outcome(code=SPEND_LIMIT_REACHED)
        except ExtractionCallError as error:
            if client.extraction_id is None:
                return Outcome(code=error.error.code)
            last = error.calls[-1].result if error.calls else None
            details = store.RunRecord(
                extraction_id=client.extraction_id,
                model=last.model if last else None,
                prompt_version=client.last_prompt_version,
                prompt_sha256=client.last_prompt_sha256,
                raw_output=last.raw_output if last else None,
                parsed=None,
                validation_errors=last.validation_errors if last else (),
                warnings=(),
                sources=(),
                grounding_checked=None,
            )
            return Outcome(code=error.error.code, extra=store.failed_details_hook(details, claim))
        if client.extraction_id is None:
            # Every result comes from at least one call; none means a bug, not a document.
            log.error("worker.no_call", job_id=str(claim.job_id))
            return Outcome(code=INTERNAL_ERROR)
        run = store.run_record(result, client.extraction_id)
        if result.status == "extracted" and run.parsed is not None:
            return Outcome(extra=store.succeeded_hook(run, claim))
        return Outcome(
            code=result.error_code or INTERNAL_ERROR, extra=store.failed_details_hook(run, claim)
        )

    return step
