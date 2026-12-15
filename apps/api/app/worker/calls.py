"""Every provider call persisted as it returns, behind the spend cap (M1 PR 14 plan D4;
ADR 0013, 0014; OD11; Q-PR14-3, Q-PR14-4; M1-COST worker part).

`PersistingLLMClient` wraps the worker's LLM client for one run:

Before each call, in one fenced transaction (the fence row-locks the job, so a reclaim
waits): stop if the run lost its job (the call is never sent); refuse a third call of a
purpose; refuse when today's spend + this call's reserve would pass the org's cap
(`SpendLimitError`, deferred); on the first call only, create the run's extraction row and
set the document's printed page count. Then commit, and call the provider with **no
transaction or connection open**.

After the call (or its `LLMError`), one transaction writes its `llm_calls` row, even when
the run lost its job meanwhile (`fenced = true`, so the spend sum still sees it); the run
then stops (`FencedError`) and makes no further call or write.

`reserve_usd` is the whole call's reserve, every SDK attempt included (Q-PR14-3): what the
cap charged before the call.
"""

import asyncio
import contextlib
from collections import Counter
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

import structlog
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncEngine

from app.llm import pricing
from app.llm.client import LLMClient
from app.llm.errors import LLMError
from app.llm.prompts import load_prompt
from app.llm.types import LLMResult, StructuredRequest
from app.worker import extraction_store as store
from app.worker.db import scoped_to_org
from app.worker.errors import INTERNAL_ERROR, JobError
from app.worker.queue import Claim, FencedError, fenced, owns

log = structlog.get_logger(__name__)

MAX_ATTEMPTS_PER_PURPOSE: Final = 2  # llm_calls_attempt_valid: the first and the retry
_PURPOSES: Final = {"extract_po": "extract", "map_columns": "map_columns"}
LLM_CONFIG: Final = "llm_config"


class SpendLimitError(Exception):
    """The org's daily spend cap: the call was not sent. The run is deferred."""


def _purpose(prompt_version: str) -> str:
    name = prompt_version.split("/", 1)[0]
    try:
        return _PURPOSES[name]
    except KeyError:
        raise JobError(INTERNAL_ERROR) from None


def _prompt_sha256(prompt_version: str) -> str | None:
    name, _, version = prompt_version.partition("/v")
    if not version.isdigit():
        return None
    return load_prompt(name, int(version)).sha256


def _failed_row(base: dict[str, Any], code: str, request_id: str | None) -> dict[str, Any]:
    return {
        **base,
        "outcome": "transport_error",
        "error_code": code,
        "stop_reason": None,
        "latency_ms": None,
        "input_tokens": None,
        "output_tokens": None,
        "retries_taken": 0,
        "cost_usd": None,
        "provider_request_id": request_id,
        "raw_output": None,
        "validation_error_count": 0,
    }


class PersistingLLMClient:
    def __init__(
        self,
        inner: LLMClient,
        engine: AsyncEngine,
        claim: Claim,
        *,
        parse_path: str,
        page_count: int | None,
        limit_usd: Decimal,
        max_retries: int,
    ) -> None:
        self._inner = inner
        self.provider = inner.provider
        self._engine = engine
        self._claim = claim
        self._parse_path = parse_path
        self._page_count = page_count
        self._limit = limit_usd
        self._max_retries = max_retries
        self._attempts: Counter[str] = Counter()
        self.extraction_id: UUID | None = None
        # The last call sent: a failed run's details name its prompt (plan D6).
        self.last_prompt_version: str | None = None
        self.last_prompt_sha256: str | None = None

    async def _before(self, reserve: Decimal) -> UUID:
        claim = self._claim
        async with fenced(self._engine, claim) as (conn, _state):
            spent = Decimal(
                (await conn.execute(store.SPENT_TODAY, {"org": claim.org_id})).one().spent
            )
            if spent + reserve > self._limit:
                log.warning("worker.spend_limit", job_id=str(claim.job_id))
                raise SpendLimitError
            extraction_id = self.extraction_id
            if extraction_id is None:
                # ADR 0014: the row exists only after the parse is stored and the first
                # spend check passed (Q-PR14-4).
                extraction_id = (
                    await conn.execute(
                        store.INSERT_EXTRACTION,
                        {
                            "org": claim.org_id,
                            "doc": claim.document_id,
                            "job": claim.job_id,
                            "parse_path": self._parse_path,
                        },
                    )
                ).scalar_one()
                if self._page_count is not None:
                    await conn.execute(
                        store.SET_PAGE_COUNT,
                        {"org": claim.org_id, "doc": claim.document_id, "pages": self._page_count},
                    )
        # Kept only once committed: a failed commit leaves no row to point at.
        self.extraction_id = extraction_id
        return extraction_id

    async def _record(self, row: dict[str, object]) -> bool:
        """Writes the call's row; whether this run still owns its job. A row that can't be
        written is logged (`worker.call_row_lost`, the job id and class name only: the
        spend sum misses that call; plan R4) and the error re-raised."""
        claim = self._claim
        try:
            async with self._engine.begin() as conn:
                await scoped_to_org(conn, claim.org_id)
                owned = await owns(conn, claim)
                await conn.execute(store.INSERT_LLM_CALL, {**row, "fenced": not owned})
        except Exception as error:
            log.error("worker.call_row_lost", job_id=str(claim.job_id), error=type(error).__name__)
            raise
        if not owned:
            log.warning("worker.fenced_call", job_id=str(claim.job_id))
        return owned

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        purpose = _purpose(request.prompt_version)
        attempt = self._attempts[purpose] + 1
        if attempt > MAX_ATTEMPTS_PER_PURPOSE:
            log.error("worker.too_many_calls", job_id=str(self._claim.job_id), purpose=purpose)
            raise JobError(INTERNAL_ERROR)
        try:
            reserve = pricing.call_reserve_usd(request, max_retries=self._max_retries)
        except pricing.UnpricedModelError:
            raise JobError(LLM_CONFIG) from None
        prompt_sha256 = _prompt_sha256(request.prompt_version)
        extraction_id = await self._before(reserve)
        self._attempts[purpose] = attempt
        self.last_prompt_version, self.last_prompt_sha256 = request.prompt_version, prompt_sha256

        base: dict[str, Any] = {
            "org": self._claim.org_id,
            "extraction": extraction_id,
            "purpose": purpose,
            "attempt": attempt,
            "provider": self.provider,
            "model": request.model,
            "prompt_version": request.prompt_version,
            "prompt_sha256": prompt_sha256,
            "reserve_usd": reserve,
        }
        try:
            result = await self._inner.extract(request)
        except LLMError as error:
            owned = await self._record(_failed_row(base, error.code, error.provider_request_id))
            if not owned:
                raise FencedError from None
            raise
        except BaseException:
            # Anything else after the call was sent (a cancellation, a bug in parsing the
            # answer) may have been billed: its row charges the whole reserve (cost null),
            # written even while cancelled (`sec` PR 14 L-1), then the error goes on.
            row = _failed_row(base, INTERNAL_ERROR, None)
            with contextlib.suppress(Exception):
                await asyncio.shield(self._record(row))
            raise
        owned = await self._record(
            {
                **base,
                "model": result.model,
                "outcome": result.outcome,
                "error_code": None,
                "stop_reason": result.stop_reason,
                "latency_ms": result.latency_ms,
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "retries_taken": result.retries_taken,
                "cost_usd": result.cost_usd,
                "provider_request_id": result.provider_request_id,
                "raw_output": result.raw_output,
                "validation_error_count": len(result.validation_errors),
            }
        )
        if not owned:
            raise FencedError
        return result
