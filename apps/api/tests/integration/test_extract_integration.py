"""The extract_document step on the real stack (M1 PR 14 plan "Integration"; criteria 1-11).

Upload through the PR 13 API (ASGI), then one worker tick on the real po_worker login with
the real storage client (secret key), the real parse child and FakeLLMClient only: no key,
no network call to a provider. Every org, document, job, extraction, llm_calls row and
object in both buckets is removed afterwards (P5).

claim_job is global FIFO, so each test first asserts that no live job exists outside its
own orgs (Q-PR12-6).
"""

import hashlib
import io
import json
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from reportlab.lib import pdfencrypt
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import Settings
from app.db import sqlstate, to_async_url
from app.extraction.parse_record import stored_sha256
from app.extraction.pipeline import pipeline_settings
from app.extraction.schema import PurchaseOrderExtraction
from app.llm.errors import LLMError
from app.llm.fake import FakeLLMClient, FakeResponse
from app.logging import configure_logging
from app.worker import extraction_store as store
from app.worker import make_queue_tick, queue
from app.worker.db import scoped_to_org
from app.worker.steps import STEPS, ExtractDeps, build_steps
from app.worker.steps import extract_document as step_module
from app.worker.storage import PARSE_BUCKET, SOURCE_BUCKET, WorkerStorage, parse_path
from evals.run import FIXTURES_DIR
from tests.evals.replay_support import oracle_answer
from tests.extraction.inputs.files import make_pdf
from tests.integration.storage_support import Env, World, storage_status, user_headers
from tests.integration.storage_support import upload as storage_upload
from tests.integration.test_upload_api import _app, post
from tests.integration_support import require_env

pytestmark = pytest.mark.integration

LEASE = 1500
PIPELINE = pipeline_settings(
    Settings(
        _env_file=None,
        llm_extraction_model="claude-sonnet-5-5",
        llm_mapping_model="claude-haiku-5-5",
    )
)
# kind -> (fixture, extension, printed page count)
HAPPY = {
    "pdf": ("pdf_grid_basic", "pdf", 1),
    "png": ("scan_png_screenshot", "png", 1),
    "jpeg": ("scan_jpg_phone_photo", "jpg", 1),
    "eml": ("eml_plain_inline_table", "eml", None),
    "csv": ("csv_utf8_bom", "csv", None),
    "xlsx": ("xlsx_headings_row1", "xlsx", None),
}


@dataclass
class Run:
    llm: FakeLLMClient
    claimed: bool


@dataclass
class Stack:
    world: World
    api: httpx.AsyncClient
    worker: AsyncEngine

    @property
    def env(self) -> Env:
        return self.world.env

    async def upload(self, data: bytes, ext: str = "pdf") -> UUID:
        response = await post(self.api, self.world.uploader, self.world.org_a, data, f"po.{ext}")
        assert response.status_code == 201, response.status_code
        return UUID(response.json()["id"])

    async def run(
        self,
        responses: list[FakeResponse | LLMError] | None = None,
        *,
        limit: Decimal = Decimal(5),
        worker_id: str = "it-extract-a",
        llm: Any = None,
    ) -> Run:
        await self.no_foreign_live_job()
        fake = FakeLLMClient(responses or [])
        storage = WorkerStorage.create(self.env.supabase_url, SecretStr(self.env.secret_key))
        deps = ExtractDeps(
            storage=storage,
            llm=llm or fake,
            pipeline=PIPELINE,
            limit_usd=limit,
            max_retries=2,
        )
        steps = build_steps(STEPS, deps)
        rng = random.Random(3)  # noqa: S311 - seeded jitter in a test
        tick = make_queue_tick(self.worker, worker_id, LEASE, steps, rng=rng)
        try:
            claimed = await tick()
        finally:
            await storage.aclose()
        return Run(fake, claimed)

    async def no_foreign_live_job(self) -> None:
        row = await self.row(
            "select count(*) as n from public.jobs where status in ('queued', 'running')"
            " and not (org_id = any($1::uuid[]))",
            [self.world.org_a, self.world.org_b],
        )
        assert row["n"] == 0, "a live job of another test: claim_job is global FIFO"

    async def row(self, sql: str, *args: object) -> asyncpg.Record:
        conn = await asyncpg.connect(self.env.admin_db)
        try:
            found = await conn.fetchrow(sql, *args)
        finally:
            await conn.close()
        assert found is not None
        return found

    async def rows(self, sql: str, *args: object) -> list[asyncpg.Record]:
        conn = await asyncpg.connect(self.env.admin_db)
        try:
            return list(await conn.fetch(sql, *args))
        finally:
            await conn.close()

    async def execute(self, sql: str, *args: object) -> None:
        conn = await asyncpg.connect(self.env.admin_db)
        try:
            await conn.execute(sql, *args)
        finally:
            await conn.close()

    async def document(self, doc: UUID) -> asyncpg.Record:
        return await self.row(
            "select status, error_code, page_count, sha256, storage_path"
            " from public.documents where id = $1",
            doc,
        )

    async def job(self, doc: UUID) -> asyncpg.Record:
        return await self.row(
            "select id, status, attempts, requeues, last_error, run_after"
            " from public.jobs where document_id = $1",
            doc,
        )

    async def extractions(self, doc: UUID) -> list[asyncpg.Record]:
        return await self.rows(
            "select id, status, error_code, parsed, parse_path, raw_output, validation_errors,"
            " model, prompt_version, prompt_sha256, cost_usd, input_tokens, output_tokens,"
            " latency_ms, schema_version, warnings, sources, grounding_checked"
            " from public.extractions where document_id = $1 order by created_at",
            doc,
        )

    async def calls(self, doc: UUID) -> list[asyncpg.Record]:
        return await self.rows(
            "select c.purpose, c.attempt, c.outcome, c.error_code, c.fenced, c.cost_usd,"
            " c.reserve_usd, c.retries_taken, c.extraction_id, c.provider, c.model,"
            " c.prompt_version, c.latency_ms, c.input_tokens, c.output_tokens, c.raw_output"
            " from public.llm_calls c join public.extractions e on e.id = c.extraction_id"
            " where e.document_id = $1 order by c.created_at",
            doc,
        )

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        key = self.env.secret_key
        return {"apikey": key, "Authorization": f"Bearer {key}", **(extra or {})}

    async def object(self, bucket: str, path: str) -> bytes | None:
        async with httpx.AsyncClient(base_url=self.env.supabase_url, timeout=60) as client:
            response = await client.get(
                f"/storage/v1/object/authenticated/{bucket}/{path}", headers=self._headers()
            )
        if storage_status(response) == 404:
            return None
        assert response.status_code == 200, storage_status(response)
        return response.content

    async def put_object(self, bucket: str, path: str, data: bytes, mime: str) -> None:
        async with httpx.AsyncClient(base_url=self.env.supabase_url, timeout=60) as client:
            response = await client.post(
                f"/storage/v1/object/{bucket}/{path}",
                content=data,
                headers=self._headers({"Content-Type": mime, "x-upsert": "true"}),
            )
        assert response.status_code == 200, storage_status(response)

    async def delete_object(self, bucket: str, path: str) -> None:
        async with httpx.AsyncClient(base_url=self.env.supabase_url, timeout=60) as client:
            response = await client.request(
                "DELETE",
                f"/storage/v1/object/{bucket}",
                headers=self._headers(),
                json={"prefixes": [path]},
            )
        assert response.status_code == 200, storage_status(response)

    async def object_version(self, bucket: str, path: str) -> Any:
        found = await self.rows(
            "select version, updated_at from storage.objects where bucket_id = $1 and name = $2",
            bucket,
            path,
        )
        return tuple(found[0]) if found else None


@pytest.fixture
async def stack(world: World, env: Env, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Stack]:
    worker = create_async_engine(to_async_url(require_env("INTEGRATION_WORKER_DATABASE_URL")))
    try:
        async with _app(env, monkeypatch) as api:
            yield Stack(world, api, worker)
    finally:
        await worker.dispose()


def _source(name: str, ext: str) -> bytes:
    return (FIXTURES_DIR / name / f"source.{ext}").read_bytes()


def _ok(answer: str) -> FakeResponse:
    return FakeResponse(raw_output=answer, input_tokens=1200, output_tokens=300)


PO_ANSWER = oracle_answer("pdf_grid_basic")
PO_SOURCE = _source("pdf_grid_basic", "pdf")


# ===== criterion 2: one happy path per input type =====
@pytest.mark.parametrize("kind", list(HAPPY))
async def test_each_input_type_ends_extracted(stack: Stack, kind: str) -> None:
    name, ext, pages = HAPPY[kind]
    data = _source(name, ext)
    doc = await stack.upload(data, ext)

    answer = oracle_answer(name)
    run = await stack.run([_ok(answer)])

    assert run.claimed and len(run.llm.requests) == 1
    document = await stack.document(doc)
    assert (document["status"], document["error_code"]) == ("extracted", None)
    assert document["page_count"] == pages
    job = await stack.job(doc)
    assert (job["status"], job["last_error"]) == ("succeeded", None)

    (extraction,) = await stack.extractions(doc)
    assert (extraction["status"], extraction["error_code"]) == ("succeeded", None)
    assert extraction["schema_version"] == "po_extraction.v1"
    expected = json.loads((FIXTURES_DIR / name / "expected.json").read_text(encoding="utf-8"))
    assert PurchaseOrderExtraction.model_validate(
        json.loads(extraction["parsed"])
    ) == PurchaseOrderExtraction.model_validate(expected)
    assert extraction["parse_path"] == parse_path(stack.world.org_a, doc)
    assert extraction["prompt_sha256"] and extraction["model"]

    (call,) = await stack.calls(doc)
    assert (call["outcome"], call["fenced"], call["attempt"]) == ("ok", False, 1)
    assert call["purpose"] == ("map_columns" if kind in ("csv", "xlsx") else "extract")
    assert call["cost_usd"] is not None and call["cost_usd"] == extraction["cost_usd"]
    assert call["reserve_usd"] > 0
    # M1 acceptance criterion 2 on the real table: the run's record of model, prompt, raw
    # output, latency, tokens and cost (whole-diff qa M-1).
    sheet = kind in ("csv", "xlsx")
    assert extraction["prompt_version"] == ("map_columns/v1" if sheet else "extract_po/v2")
    assert extraction["model"] == ("claude-haiku-5-5" if sheet else "claude-sonnet-5-5")
    assert extraction["raw_output"] == answer
    assert (extraction["input_tokens"], extraction["output_tokens"]) == (1200, 300)
    assert extraction["latency_ms"] is not None and extraction["latency_ms"] >= 0
    assert (call["provider"], call["model"], call["prompt_version"]) == (
        "fake",
        extraction["model"],
        extraction["prompt_version"],
    )
    assert (call["input_tokens"], call["output_tokens"], call["latency_ms"]) == (
        1200,
        300,
        extraction["latency_ms"],
    )
    assert call["raw_output"] == answer

    record = await stack.object(PARSE_BUCKET, parse_path(stack.world.org_a, doc))
    assert record is not None
    assert stored_sha256(record) == hashlib.sha256(data).hexdigest()


# ===== the original is proven before it is parsed =====
async def test_a_swapped_object_is_source_mismatch_and_never_parsed(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    document = await stack.document(doc)
    # Same size, same magic bytes, other content.
    swapped = PO_SOURCE[:-8] + b"%swap%\n\n"
    assert len(swapped) == len(PO_SOURCE) and swapped != PO_SOURCE
    await stack.put_object(SOURCE_BUCKET, document["storage_path"], swapped, "application/pdf")

    run = await stack.run([_ok(PO_ANSWER)])

    assert run.llm.requests == []
    document = await stack.document(doc)
    assert (document["status"], document["error_code"]) == ("failed", "source_mismatch")
    assert await stack.extractions(doc) == []
    assert await stack.object(PARSE_BUCKET, parse_path(stack.world.org_a, doc)) is None


async def test_a_deleted_object_is_source_missing(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    await stack.delete_object(SOURCE_BUCKET, (await stack.document(doc))["storage_path"])

    run = await stack.run([_ok(PO_ANSWER)])

    assert run.llm.requests == []
    document = await stack.document(doc)
    assert (document["status"], document["error_code"]) == ("failed", "source_missing")
    assert await stack.extractions(doc) == []


async def test_a_password_pdf_is_unsupported_with_no_record_and_no_extraction(
    stack: Stack,
) -> None:
    locked = make_pdf(["PO 1"], encrypt=pdfencrypt.StandardEncryption("user", "owner"))
    doc = await stack.upload(locked)

    run = await stack.run([_ok(PO_ANSWER)])

    assert run.llm.requests == []
    document = await stack.document(doc)
    assert (document["status"], document["error_code"]) == ("failed", "unsupported_pdf")
    assert await stack.extractions(doc) == []
    assert await stack.object(PARSE_BUCKET, parse_path(stack.world.org_a, doc)) is None


# ===== the parse record: kept when the same, overwritten otherwise (D3) =====
async def _rerun(stack: Stack, doc: UUID) -> None:
    await stack.execute(
        "select private.admin_rerun_document($1, 'integration test', 'rerun after a fix')", doc
    )


async def test_a_rerun_keeps_the_same_record_untouched(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    bad = FakeResponse(raw_output='{"not": "a po"}')
    await stack.run([bad, bad])
    path = parse_path(stack.world.org_a, doc)
    assert (await stack.document(doc))["error_code"] == "schema_validation_failed"
    first = await stack.object(PARSE_BUCKET, path)
    version = await stack.object_version(PARSE_BUCKET, path)

    await _rerun(stack, doc)
    await stack.run([_ok(PO_ANSWER)])

    assert (await stack.document(doc))["status"] == "extracted"
    assert await stack.object(PARSE_BUCKET, path) == first
    assert await stack.object_version(PARSE_BUCKET, path) == version  # never rewritten
    assert [e["status"] for e in await stack.extractions(doc)] == ["failed", "succeeded"]


async def test_a_record_of_another_file_is_overwritten(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    path = parse_path(stack.world.org_a, doc)
    other = json.dumps({"schema": "parse.v1", "sha256": "0" * 64}).encode()
    await stack.put_object(PARSE_BUCKET, path, other, "application/json")

    await stack.run([_ok(PO_ANSWER)])

    record = await stack.object(PARSE_BUCKET, path)
    assert record is not None and stored_sha256(record) == hashlib.sha256(PO_SOURCE).hexdigest()


# ===== the spend cap (ADR 0014; criterion 5) =====
async def _spent(stack: Stack, org: UUID) -> Decimal:
    """The worker's own sum (extraction_store.SPENT_TODAY) on the po_worker login."""
    async with stack.worker.begin() as conn:
        await scoped_to_org(conn, org)
        return Decimal((await conn.execute(store.SPENT_TODAY, {"org": org})).one().spent)


async def test_a_cap_below_the_first_reserve_defers_with_no_extraction(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)

    run = await stack.run([_ok(PO_ANSWER)], limit=Decimal("0.000001"))

    assert run.llm.requests == []
    assert await stack.extractions(doc) == []
    document = await stack.document(doc)
    assert (document["status"], document["error_code"]) == ("extracting", "spend_limit_reached")
    job = await stack.job(doc)
    assert (job["status"], job["attempts"], job["requeues"]) == ("queued", 0, 1)
    assert job["last_error"] == "spend_limit_reached"
    # The parse record exists: the cap is checked once the parse is stored (Q-PR14-4).
    assert await stack.object(PARSE_BUCKET, parse_path(stack.world.org_a, doc)) is not None


async def test_a_cap_that_allows_the_first_call_but_not_the_retry(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    # The first answer is invalid and costs $4 (2M input tokens at $2/MTok): the retry's
    # check sees $4 + its reserve > $2, while the first call's reserve alone was below $2.
    costly_bad = FakeResponse(raw_output='{"not": "a po"}', input_tokens=2_000_000)

    run = await stack.run([costly_bad, _ok(PO_ANSWER)], limit=Decimal(2))

    assert len(run.llm.requests) == 1
    (call,) = await stack.calls(doc)
    assert call["reserve_usd"] < 2 <= call["cost_usd"]
    (extraction,) = await stack.extractions(doc)
    assert (extraction["status"], extraction["error_code"]) == ("failed", "spend_limit_reached")
    job = await stack.job(doc)
    assert (job["status"], job["requeues"], job["last_error"]) == (
        "queued",
        1,
        "spend_limit_reached",
    )
    assert await _spent(stack, stack.world.org_a) == call["cost_usd"]


# ===== criterion 9: transient on call 1, then success =====
async def test_a_transient_error_then_success_counts_both_calls(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)

    await stack.run([LLMError("llm_unavailable")])

    job = await stack.job(doc)
    assert (job["status"], job["attempts"], job["last_error"]) == (
        "queued",
        1,
        "llm_unavailable",
    )
    (first,) = await stack.extractions(doc)
    assert (first["status"], first["error_code"]) == ("failed", "llm_unavailable")
    await stack.execute("update public.jobs set run_after = now() where id = $1", job["id"])

    await stack.run([_ok(PO_ANSWER)])

    assert (await stack.document(doc))["status"] == "extracted"
    assert [e["status"] for e in await stack.extractions(doc)] == ["failed", "succeeded"]
    transport, ok = await stack.calls(doc)
    assert (transport["outcome"], transport["error_code"], transport["cost_usd"]) == (
        "transport_error",
        "llm_unavailable",
        None,
    )
    assert ok["outcome"] == "ok"
    # The unpriced transport_error row counts at its reserve (ADR 0014).
    expected = transport["reserve_usd"] + ok["cost_usd"]
    assert await _spent(stack, stack.world.org_a) == expected


# ===== M1 acceptance criteria 2 and 3: the schema retry is two llm_calls rows =====
async def test_invalid_then_valid_writes_both_calls_and_sums_them(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    bad = FakeResponse(raw_output='{"not": "a po"}', input_tokens=1000, output_tokens=20)

    run = await stack.run([bad, _ok(PO_ANSWER)])

    assert run.claimed and len(run.llm.requests) == 2
    assert (await stack.document(doc))["status"] == "extracted"
    (extraction,) = await stack.extractions(doc)
    assert extraction["status"] == "succeeded"
    first, second = await stack.calls(doc)
    assert [(c["purpose"], c["attempt"], c["outcome"]) for c in (first, second)] == [
        ("extract", 1, "invalid_output"),
        ("extract", 2, "ok"),
    ]
    assert first["extraction_id"] == second["extraction_id"] == extraction["id"]
    assert (first["raw_output"], second["raw_output"]) == ('{"not": "a po"}', PO_ANSWER)
    # The extraction's totals are the sums over both calls; its raw output is the last one.
    assert (extraction["input_tokens"], extraction["output_tokens"]) == (2200, 320)
    assert extraction["cost_usd"] == first["cost_usd"] + second["cost_usd"]
    assert extraction["latency_ms"] == first["latency_ms"] + second["latency_ms"]
    assert extraction["raw_output"] == PO_ANSWER
    assert extraction["prompt_version"] == "extract_po/v2"
    assert await _spent(stack, stack.world.org_a) == extraction["cost_usd"]


# ===== criterion 8: a run that loses its job during a call =====
class _Reclaimed:
    """During the call, the lease runs out and a second worker reclaims the job."""

    provider = "fake"

    def __init__(self, stack: Stack, doc: UUID) -> None:
        self.stack, self.doc = stack, doc
        self.inner = FakeLLMClient([_ok(PO_ANSWER)])
        self.reclaimed: Any = None

    async def extract(self, request: Any) -> Any:
        job = await self.stack.job(self.doc)
        await self.stack.execute(
            "update public.jobs set locked_at = now() - interval '1501 seconds' where id = $1",
            job["id"],
        )
        self.reclaimed = await queue.claim(self.stack.worker, "it-extract-b", LEASE)
        return await self.inner.extract(request)


async def test_a_fenced_out_run_writes_only_its_fenced_call(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    llm = _Reclaimed(stack, doc)

    run = await stack.run(llm=llm)

    assert run.claimed and len(llm.inner.requests) == 1  # no retry, no second request
    assert llm.reclaimed is not None and llm.reclaimed.document_id == doc
    (call,) = await stack.calls(doc)
    assert (call["outcome"], call["fenced"]) == ("ok", True)
    (extraction,) = await stack.extractions(doc)
    # claim_job failed A's extraction; A wrote nothing after the call (criterion 8).
    assert (extraction["status"], extraction["error_code"]) == ("failed", "lease_expired")
    assert extraction["parsed"] is None and extraction["raw_output"] is None
    document = await stack.document(doc)
    assert (document["status"], document["error_code"]) == ("extracting", None)
    job = await stack.row(
        "select status, locked_by, attempts from public.jobs where document_id = $1", doc
    )
    assert (job["status"], job["locked_by"], job["attempts"]) == ("running", "it-extract-b", 2)
    # The fenced row still counts (its cost).
    assert await _spent(stack, stack.world.org_a) == call["cost_usd"]


# ===== criterion 10: no connection checked out during download, parse and calls =====
async def test_no_connection_is_held_during_storage_parse_or_a_call(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, list[int]] = {}

    def record(name: str) -> None:
        seen.setdefault(name, []).append(stack.worker.pool.checkedout())  # type: ignore[attr-defined]

    for name in ("download_original", "get_parse_record", "put_parse_record"):
        original = getattr(WorkerStorage, name)

        def wrapped(
            self: Any, *args: Any, _original: Any = original, _name: str = name, **kwargs: Any
        ) -> Any:
            record(_name)
            return _original(self, *args, **kwargs)

        monkeypatch.setattr(WorkerStorage, name, wrapped)
    real_parse = step_module.parse_isolated

    def parse(data: bytes) -> Any:
        record("parse")
        return real_parse(data)

    monkeypatch.setattr(step_module, "parse_isolated", parse)

    class Watching(FakeLLMClient):
        async def extract(self, request: Any) -> Any:
            record("call")
            return await super().extract(request)

    doc = await stack.upload(PO_SOURCE)
    bad = FakeResponse(raw_output='{"not": "a po"}')
    await stack.run(llm=Watching([bad, _ok(PO_ANSWER)]))

    assert (await stack.document(doc))["status"] == "extracted"
    assert seen == {
        "download_original": [0],
        "get_parse_record": [0],
        "put_parse_record": [0],
        "parse": [0],
        "call": [0, 0],
    }


# ===== criterion 11, dynamic half: what po_worker may do to a document =====
_STATUSES = ("awaiting_upload", "received", "extracting", "extracted", "failed")
_PATH = {
    "awaiting_upload": (),
    "received": ("received",),
    "extracting": ("received", "extracting"),
    "extracted": ("received", "extracting", "extracted"),
    "failed": ("failed",),
}


async def test_po_worker_moves_a_document_exactly_along_its_pairs(stack: Stack) -> None:
    org = stack.world.org_a
    results: dict[tuple[str, str], bool] = {}
    for old in _STATUSES:
        for new in _STATUSES:
            if old == new:
                continue
            doc = uuid4()
            await stack.execute(
                "insert into public.documents (id, org_id, storage_path, mime, sha256,"
                " size_bytes, original_filename) values ($1, $2, $3, 'application/pdf', $4,"
                " 10, 'po.pdf')",
                doc,
                org,
                f"{org}/{doc}/original",
                doc.hex * 2,
            )
            for status in _PATH[old]:
                code = "invalid_file" if status == "failed" else None
                await stack.execute(
                    "update public.documents set status = $2, error_code = $3 where id = $1",
                    doc,
                    status,
                    code,
                )
            try:
                async with stack.worker.begin() as conn:
                    await scoped_to_org(conn, org)
                    await conn.execute(
                        text(
                            "update public.documents set status = :new,"
                            " error_code = case when :new = 'failed' then 'invalid_file'"
                            " else null end where id = :doc"
                        ),
                        {"new": new, "doc": doc},
                    )
                results[(old, new)] = True
            except DBAPIError as error:
                assert sqlstate(error) in ("23514", "42501"), sqlstate(error)
                results[(old, new)] = False

    allowed = {pair for pair, ok in results.items() if ok}
    assert allowed == store.WORKER_DOCUMENT_TRANSITIONS
    assert len(results) == 20


# ===== criterion 16 on the real stack: no canary in any log line =====
async def test_no_canary_in_the_logs_of_a_real_run(
    stack: Stack, capsys: pytest.CaptureFixture[str]
) -> None:
    text_canary = "CANARYTEXT9F2B"
    output_canary = "CANARY-OUT-77A1"
    filename_canary = "CANARY-NAME-3c1d"
    data = make_pdf([f"PURCHASE ORDER {text_canary}", "Item A-100 qty 4"])
    stream = io.StringIO()
    configure_logging(stream=stream)
    response = await post(
        stack.api, stack.world.uploader, stack.world.org_a, data, f"{filename_canary}.pdf"
    )
    assert response.status_code == 201
    answer = json.loads(PO_ANSWER)
    answer["header"]["customer_po_number"] = output_canary

    await stack.run([FakeResponse(raw_output=json.dumps(answer))])

    out, err = capsys.readouterr()
    logs = stream.getvalue() + out + err
    assert "worker.claimed" in logs  # the run did log
    for canary in (text_canary, output_canary, filename_canary, hashlib.sha256(data).hexdigest()):
        assert canary not in logs, canary


# ===== the owner's condition: parses is server-side only (Q-PR14-2, D2a) =====
async def test_a_member_cannot_read_sign_or_list_its_own_parse_record(stack: Stack) -> None:
    # The owner's condition on `parses`, over HTTP (pgTAP 19 covers it in SQL): no read,
    # sign, list, info, write, copy or move for an org admin, nor with the publishable key
    # alone. `sec` PR 14 L-3 widened it and added a storage-level positive control.
    doc = await stack.upload(PO_SOURCE)
    await stack.run([_ok(PO_ANSWER)])
    org = stack.world.org_a
    path = parse_path(org, doc)
    record = await stack.object(PARSE_BUCKET, path)
    assert record is not None  # it exists (secret key)
    # A registered, still pending document: its original is the member's to read (control).
    pending_path = await stack.world.register(org, stack.world.uploader)
    assert await storage_upload(stack.world, stack.world.uploader, pending_path) == 200
    await stack.execute(
        "update public.memberships set role = 'admin' where org_id = $1 and user_id = $2",
        org,
        stack.world.uploader.id,
    )
    headers = user_headers(stack.world, stack.world.uploader)
    planted = {
        "upload": f"{org}/{doc}/member-upload.json",
        "copy": f"{org}/{doc}/member-copy.json",
        "move": f"{org}/{doc}/member-move.json",
    }

    def transfer(destination: str) -> dict[str, str]:
        return {
            "bucketId": SOURCE_BUCKET,
            "sourceKey": pending_path,
            "destinationBucket": PARSE_BUCKET,
            "destinationKey": destination,
        }

    async with httpx.AsyncClient(base_url=stack.env.supabase_url, timeout=60) as client:
        # Positive controls: the JWT works for storage-api itself.
        control = await client.get(
            f"/storage/v1/object/authenticated/{SOURCE_BUCKET}/{pending_path}", headers=headers
        )
        me = await client.get("/auth/v1/user", headers=headers)
        download = await client.get(
            f"/storage/v1/object/authenticated/{PARSE_BUCKET}/{path}", headers=headers
        )
        info = await client.get(f"/storage/v1/object/info/{PARSE_BUCKET}/{path}", headers=headers)
        sign = await client.post(
            f"/storage/v1/object/sign/{PARSE_BUCKET}/{path}",
            headers=headers,
            json={"expiresIn": 60},
        )
        lists = [
            await client.post(
                f"/storage/v1/object/{route}/{PARSE_BUCKET}",
                headers=headers,
                json={"prefix": prefix, "limit": 10},
            )
            for route in ("list", "list-v2")
            for prefix in (f"{org}/{doc}", f"{org}/", "")
        ]
        public = await client.get(f"/storage/v1/object/public/{PARSE_BUCKET}/{path}")
        key_only = await client.get(
            f"/storage/v1/object/authenticated/{PARSE_BUCKET}/{path}",
            headers={"apikey": stack.env.publishable_key},
        )
        writes = [
            await client.post(
                f"/storage/v1/object/{PARSE_BUCKET}/{planted['upload']}",
                headers={**headers, "Content-Type": "application/json", "x-upsert": "true"},
                content=b"{}",
            ),
            await client.put(
                f"/storage/v1/object/{PARSE_BUCKET}/{path}",
                headers={**headers, "Content-Type": "application/json"},
                content=b"{}",
            ),
            await client.post(
                "/storage/v1/object/copy", headers=headers, json=transfer(planted["copy"])
            ),
            await client.post(
                "/storage/v1/object/move", headers=headers, json=transfer(planted["move"])
            ),
        ]

    assert me.status_code == 200 and me.json()["id"] == str(stack.world.uploader.id)
    assert control.status_code == 200 and control.content[:5] == b"%PDF-"
    assert storage_status(download) in (400, 404)
    assert PO_SOURCE[:20] not in download.content
    assert storage_status(info) in (400, 404)
    assert storage_status(sign) in (400, 404)
    for listed in lists:
        assert listed.status_code != 200 or not _listed_names(listed.json())
    assert storage_status(public) in (400, 404)
    assert storage_status(key_only) in (400, 401, 403, 404)
    for write in writes:
        assert 400 <= storage_status(write) < 500
    # Nothing changed: the record is intact, nothing planted, the original not moved.
    assert await stack.object(PARSE_BUCKET, path) == record
    for name in planted.values():
        assert await stack.object(PARSE_BUCKET, name) is None
    assert await stack.object(SOURCE_BUCKET, pending_path) is not None


def _listed_names(body: Any) -> list[str]:
    """Object or folder names in a list or list-v2 answer (both shapes)."""
    if isinstance(body, list):
        return [str(item.get("name")) for item in body if isinstance(item, dict)]
    if isinstance(body, dict):
        items = [*body.get("objects", []), *body.get("folders", [])]
        return [str(item.get("name") or item.get("key")) for item in items]
    return []
