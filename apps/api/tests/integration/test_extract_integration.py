"""The extract_document step on the real stack (M1 PR 14 plan "Integration"; criteria 1-11).

Upload through the PR 13 API (ASGI), then one worker tick on the real po_worker login with
the real storage client (secret key), the real parse child and FakeLLMClient only: no key,
no network call to a provider. Every org, document, job, extraction, llm_calls row and
object in both buckets is removed afterwards (P5).

claim_job is global FIFO, so each test first asserts that no live job exists outside its
own orgs (Q-PR12-6).
"""

import hashlib
import json
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

import asyncpg
import httpx
import pytest
from pydantic import SecretStr
from reportlab.lib import pdfencrypt
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import Settings
from app.db import to_async_url
from app.extraction.parse_record import stored_sha256
from app.extraction.pipeline import pipeline_settings
from app.extraction.schema import PurchaseOrderExtraction
from app.llm.errors import LLMError
from app.llm.fake import FakeLLMClient, FakeResponse
from app.worker import make_queue_tick
from app.worker.steps import STEPS, ExtractDeps, build_steps
from app.worker.storage import PARSE_BUCKET, SOURCE_BUCKET, WorkerStorage, parse_path
from evals.run import FIXTURES_DIR
from tests.evals.replay_support import oracle_answer
from tests.extraction.inputs.files import make_pdf
from tests.integration.storage_support import Env, World, storage_status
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
            " schema_version, warnings, sources, grounding_checked"
            " from public.extractions where document_id = $1 order by created_at",
            doc,
        )

    async def calls(self, doc: UUID) -> list[asyncpg.Record]:
        return await self.rows(
            "select c.purpose, c.attempt, c.outcome, c.error_code, c.fenced, c.cost_usd,"
            " c.reserve_usd, c.retries_taken, c.extraction_id"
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

    run = await stack.run([_ok(oracle_answer(name))])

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
