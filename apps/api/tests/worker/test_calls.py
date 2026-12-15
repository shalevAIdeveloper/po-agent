"""The persisting LLM client over a fake engine (M1 PR 14 plan D4; criteria 5, 6, 10).

The real po_worker, the spend sum and a real reclaim run in test_extract_integration.py.
"""

import asyncio
import io
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy.sql.elements import TextClause

from app.llm import pricing
from app.llm.errors import LLMError
from app.llm.fake import FakeLLMClient, FakeResponse
from app.llm.prompts import load_prompt
from app.logging import configure_logging
from app.worker import extraction_store as store
from app.worker import queue
from app.worker.calls import PersistingLLMClient, SpendLimitError
from app.worker.db import _SET_ORG
from app.worker.errors import JobError
from app.worker.queue import Claim, FencedError
from tests.llm.helpers import make_request

EXTRACTION_ID = UUID("33333333-3333-4333-8333-333333333333")
MODEL = "claude-sonnet-5-5"
RAW_CANARY = '{"answer": "ACME-RAW-CANARY"}'


@dataclass
class _Result:
    row: Any = None
    scalar: Any = None

    def first(self) -> Any:
        return self.row

    def one(self) -> Any:
        return self.row

    def scalar_one(self) -> Any:
        return self.scalar


@dataclass
class _Fence:
    attempts: int = 1
    max_attempts: int = 3
    requeues: int = 0


@dataclass
class _Spent:
    spent: Decimal


@dataclass
class World:
    spent: Decimal = Decimal(0)
    # The fence answers, in order (True = still ours); the last one repeats.
    fence: list[bool] = field(default_factory=lambda: [True])
    log: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    open_transactions: int = 0
    committed: int = 0
    fail_call_row: bool = False

    def in_transaction(self) -> bool:
        return self.open_transactions > 0

    def _name(self, statement: TextClause) -> str:
        if statement is _SET_ORG:
            return "set_org"
        for module in (store, queue):
            for name, value in vars(module).items():
                if value is statement:
                    return name
        raise AssertionError("unexpected statement")

    async def execute(self, statement: TextClause, params: dict[str, Any] | None = None) -> Any:
        name = self._name(statement)
        self.log.append((name, dict(params or {})))
        if name == "_FENCE":
            owned = self.fence.pop(0) if len(self.fence) > 1 else self.fence[0]
            return _Result(row=_Fence() if owned else None)
        if name == "SPENT_TODAY":
            return _Result(row=_Spent(self.spent))
        if name == "INSERT_LLM_CALL" and self.fail_call_row:
            raise ConnectionError("db gone ACME-DB-DETAIL")
        if name == "INSERT_EXTRACTION":
            return _Result(scalar=EXTRACTION_ID)
        return _Result()

    @asynccontextmanager
    async def begin(self) -> AsyncIterator["World"]:
        self.open_transactions += 1
        try:
            yield self
        finally:
            self.open_transactions -= 1
        self.committed += 1

    @property
    def names(self) -> list[str]:
        return [name for name, _ in self.log]

    def rows(self) -> list[dict[str, Any]]:
        return [params for name, params in self.log if name == "INSERT_LLM_CALL"]


class _Inner(FakeLLMClient):
    """Asserts nothing is open while the provider is called (criterion 10)."""

    def __init__(self, world: World, *responses: Any) -> None:
        super().__init__(responses)
        self.world = world
        self.open_during_calls: list[int] = []

    async def extract(self, request: Any) -> Any:
        self.open_during_calls.append(self.world.open_transactions)
        return await super().extract(request)


def _claim() -> Claim:
    return Claim(uuid4(), uuid4(), uuid4(), "extract_document", uuid4(), "w-1")


def _client(
    world: World, inner: Any, *, limit: str = "5", page_count: int | None = 3, max_retries: int = 2
) -> PersistingLLMClient:
    return PersistingLLMClient(
        inner,
        world,  # type: ignore[arg-type]
        _claim(),
        parse_path="o/d/parse.v1.json",
        page_count=page_count,
        limit_usd=Decimal(limit),
        max_retries=max_retries,
    )


def _request(**overrides: Any) -> Any:
    return make_request(**{"model": MODEL, "prompt_version": "extract_po/v2", **overrides})


def _ok(**overrides: Any) -> FakeResponse:
    values: dict[str, Any] = {
        "raw_output": '{"answer": "x"}',
        "input_tokens": 10,
        "output_tokens": 5,
    }
    values.update(overrides)
    return FakeResponse(**values)


# ===== the order, and nothing open during the call =====
async def test_fence_spend_extraction_commit_call_then_row() -> None:
    world = World()
    inner = _Inner(world, _ok())
    client = _client(world, inner)

    await client.extract(_request())

    assert world.names == [
        "set_org",
        "_FENCE",
        "SPENT_TODAY",
        "INSERT_EXTRACTION",
        "SET_PAGE_COUNT",
        "set_org",
        "_FENCE",
        "INSERT_LLM_CALL",
    ]
    assert inner.open_during_calls == [0]
    assert world.committed == 2 and world.open_transactions == 0
    assert client.extraction_id == EXTRACTION_ID


async def test_the_second_call_creates_no_second_extraction() -> None:
    world = World()
    client = _client(world, _Inner(world, _ok(), _ok()))

    await client.extract(_request())
    await client.extract(_request())

    assert world.names.count("INSERT_EXTRACTION") == 1
    assert [(r["purpose"], r["attempt"]) for r in world.rows()] == [("extract", 1), ("extract", 2)]


@dataclass
class _FailingPageCount(World):
    """The first transaction fails after the extraction insert, so it rolls back."""

    def __post_init__(self) -> None:
        self.fail_page_count = True

    async def execute(self, statement: TextClause, params: dict[str, Any] | None = None) -> Any:
        if statement is store.SET_PAGE_COUNT and self.fail_page_count:
            self.fail_page_count = False
            raise RuntimeError("the page count write failed")
        return await super().execute(statement, params)


async def test_the_extraction_id_is_kept_only_once_its_transaction_committed() -> None:
    # A rolled-back insert leaves no row: the client must not point at it (a failed run's
    # details hook would then miss its row and end internal_error instead of its code).
    world = _FailingPageCount()
    inner = _Inner(world, _ok())
    client = _client(world, inner)

    with pytest.raises(RuntimeError):
        await client.extract(_request())

    assert client.extraction_id is None
    assert inner.open_during_calls == []  # nothing was sent
    assert world.rows() == []

    await client.extract(_request())  # the next call creates the row again
    assert world.names.count("INSERT_EXTRACTION") == 2
    assert client.extraction_id == EXTRACTION_ID


async def test_no_page_count_for_kinds_without_pages() -> None:
    world = World()
    await _client(world, _Inner(world, _ok()), page_count=None).extract(_request())
    assert "SET_PAGE_COUNT" not in world.names


# ===== the row =====
async def test_the_row_carries_the_call_and_its_whole_reserve() -> None:
    world = World()
    request = _request()
    client = _client(world, _Inner(world, _ok(raw_output=RAW_CANARY, retries_taken=1)))

    result = await client.extract(request)

    (row,) = world.rows()
    reserve = pricing.call_reserve_usd(request, max_retries=2)
    assert row["reserve_usd"] == reserve == 3 * pricing.reserve_usd(request)
    assert row["extraction"] == EXTRACTION_ID
    assert (row["purpose"], row["attempt"], row["provider"], row["model"]) == (
        "extract",
        1,
        "fake",
        MODEL,
    )
    assert row["prompt_sha256"] == load_prompt("extract_po", 2).sha256
    # The canary isn't a valid Answer: the row records the outcome the client saw.
    assert (row["outcome"], row["error_code"], row["fenced"]) == ("invalid_output", None, False)
    assert row["outcome"] == result.outcome
    assert (row["input_tokens"], row["output_tokens"], row["retries_taken"]) == (10, 5, 1)
    assert row["cost_usd"] == result.cost_usd
    assert row["raw_output"] == RAW_CANARY
    assert row["validation_error_count"] == len(result.validation_errors)


async def test_a_transport_error_writes_its_row_then_re_raises() -> None:
    world = World()
    error = LLMError("llm_unavailable", detail="ACME detail", provider_request_id="req_1")
    client = _client(world, _Inner(world, error))

    with pytest.raises(LLMError) as raised:
        await client.extract(_request())

    assert raised.value is error
    (row,) = world.rows()
    assert (row["outcome"], row["error_code"], row["provider_request_id"]) == (
        "transport_error",
        "llm_unavailable",
        "req_1",
    )
    assert row["input_tokens"] is None and row["cost_usd"] is None and row["latency_ms"] is None
    assert row["reserve_usd"] > 0


# ===== the spend cap (ADR 0014) =====
async def test_spend_plus_reserve_over_the_limit_is_refused_before_anything() -> None:
    request = _request()
    reserve = pricing.call_reserve_usd(request, max_retries=2)
    world = World(spent=Decimal(5) - reserve + Decimal("0.000001"))
    inner = _Inner(world)

    with pytest.raises(SpendLimitError):
        await _client(world, inner).extract(request)

    assert inner.requests == []
    assert "INSERT_EXTRACTION" not in world.names  # deferred at start: no extraction row
    assert world.committed == 0


async def test_spend_plus_reserve_equal_to_the_limit_passes() -> None:
    request = _request()
    world = World(spent=Decimal(5) - pricing.call_reserve_usd(request, max_retries=2))
    await _client(world, _Inner(world, _ok())).extract(request)
    assert len(world.rows()) == 1


async def test_the_retry_is_checked_again() -> None:
    request = _request()
    reserve = pricing.call_reserve_usd(request, max_retries=2)
    world = World()
    inner = _Inner(world, _ok())
    client = _client(world, inner, limit=str(reserve * 2 - Decimal("0.000001")))

    await client.extract(request)
    world.spent = reserve  # what the first call charged
    with pytest.raises(SpendLimitError):
        await client.extract(request)
    assert len(inner.requests) == 1


async def test_an_unpriced_model_is_llm_config_before_anything() -> None:
    world = World()
    with pytest.raises(JobError) as error:
        await _client(world, _Inner(world)).extract(_request(model="claude-unpriced-9"))
    assert error.value.code == "llm_config"
    assert world.log == []


# ===== purposes and attempts =====
@pytest.mark.parametrize(
    ("prompt_version", "purpose"), [("extract_po/v2", "extract"), ("map_columns/v1", "map_columns")]
)
async def test_the_purpose_comes_from_the_prompt(prompt_version: str, purpose: str) -> None:
    world = World()
    await _client(world, _Inner(world, _ok())).extract(_request(prompt_version=prompt_version))
    assert world.rows()[0]["purpose"] == purpose


async def test_a_third_call_of_a_purpose_is_refused_before_sending() -> None:
    world = World()
    inner = _Inner(world, _ok(), _ok(), _ok())
    client = _client(world, inner)
    await client.extract(_request())
    await client.extract(_request())

    with pytest.raises(JobError) as error:
        await client.extract(_request())

    assert error.value.code == "internal_error"
    assert len(inner.requests) == 2


async def test_purposes_count_separately() -> None:
    world = World()
    client = _client(world, _Inner(world, _ok(), _ok(), _ok()))
    await client.extract(_request(prompt_version="map_columns/v1"))
    await client.extract(_request(prompt_version="map_columns/v1"))
    await client.extract(_request())
    assert [(r["purpose"], r["attempt"]) for r in world.rows()] == [
        ("map_columns", 1),
        ("map_columns", 2),
        ("extract", 1),
    ]


async def test_an_unknown_prompt_is_internal_error() -> None:
    world = World()
    with pytest.raises(JobError) as error:
        await _client(world, _Inner(world)).extract(_request(prompt_version="other/v1"))
    assert error.value.code == "internal_error"


# ===== the fence =====
async def test_a_lost_fence_before_the_call_sends_nothing() -> None:
    world = World(fence=[False])
    inner = _Inner(world)
    with pytest.raises(FencedError):
        await _client(world, inner).extract(_request())
    assert inner.requests == [] and world.rows() == []


@pytest.mark.parametrize("answer", ["ok", "error"])
async def test_a_fence_lost_during_the_call_writes_a_fenced_row_then_stops(answer: str) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    world = World(fence=[True, False])
    response = _ok(raw_output=RAW_CANARY) if answer == "ok" else LLMError("llm_unavailable")
    inner = _Inner(world, response, _ok())
    client = _client(world, inner)

    with pytest.raises(FencedError):
        await client.extract(_request())

    (row,) = world.rows()
    assert row["fenced"] is True
    assert len(inner.requests) == 1
    events = [json.loads(line)["event"] for line in stream.getvalue().splitlines()]
    assert "worker.fenced_call" in events
    assert "ACME-RAW-CANARY" not in stream.getvalue()


# ===== `sec` PR 14 L-1: any end of a sent call leaves its row =====
class _Raising(_Inner):
    def __init__(self, world: World, error: BaseException) -> None:
        super().__init__(world)
        self.error = error

    async def extract(self, request: Any) -> Any:
        self.requests.append(request)
        raise self.error


@pytest.mark.parametrize(
    "error", [RuntimeError("parse bug ACME"), asyncio.CancelledError()], ids=["bug", "cancel"]
)
async def test_a_non_llm_error_after_sending_writes_a_full_reserve_row(
    error: BaseException,
) -> None:
    world = World()
    client = _client(world, _Raising(world, error))

    with pytest.raises(type(error)):
        await client.extract(_request())

    (row,) = world.rows()
    assert (row["outcome"], row["error_code"], row["cost_usd"]) == (
        "transport_error",
        "internal_error",
        None,
    )
    assert row["reserve_usd"] > 0  # the spend sum charges the whole reserve


async def test_a_row_that_cannot_be_written_is_logged_and_raised() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    world = World(fail_call_row=True)

    with pytest.raises(ConnectionError):
        await _client(world, _Inner(world, _ok(raw_output=RAW_CANARY))).extract(_request())

    lost = [
        e
        for e in map(json.loads, stream.getvalue().splitlines())
        if e["event"] == "worker.call_row_lost"
    ]
    assert [(e["error"], "job_id" in e) for e in lost] == [("ConnectionError", True)]
    assert "ACME" not in stream.getvalue()


async def test_a_lost_row_after_a_bug_keeps_the_original_error() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    world = World(fail_call_row=True)

    with pytest.raises(RuntimeError):
        await _client(world, _Raising(world, RuntimeError("bug"))).extract(_request())

    assert "worker.call_row_lost" in stream.getvalue()
