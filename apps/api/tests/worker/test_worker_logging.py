"""No document content in the worker's logs (M1 PR 14 criterion 16; ADR 0014 "Logging").

A run goes through `_run_step` with the real step, the real storage client (over a mock
transport), the real parse child and the real persisting client (over the fake engine of
test_calls.py). Five canaries: the filename, the SHA-256 of the file, its text, the model's
output and a storage error body. None may appear in any log line, whatever the ending.
"""

import hashlib
import io
import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.extraction.extract import ExtractionSettings
from app.extraction.pipeline import PipelineSettings
from app.llm.errors import LLMError
from app.llm.fake import FakeLLMClient, FakeResponse
from app.logging import configure_logging
from app.worker import _run_step
from app.worker.queue import Claim
from app.worker.steps import extract_document as step_module
from app.worker.steps.extract_document import ExtractDeps, make_extract_step
from app.worker.storage import WorkerStorage, source_path
from tests.extraction.test_extract import output
from tests.worker.test_calls import World

FILENAME_CANARY = "CANARY-FILENAME-order-7f3a.eml"
TEXT_CANARY = "CANARY-DOCUMENT-TEXT-91bd"
OUTPUT_CANARY = "CANARY-MODEL-OUTPUT-4c2e"
BODY_CANARY = "CANARY-STORAGE-BODY-0d55"
SETTINGS = ExtractionSettings(model="claude-sonnet-5-5", max_output_tokens=4000, effort="medium")
PIPELINE = PipelineSettings(extraction=SETTINGS, mapping=SETTINGS)
EML = (
    "From: buyer@example.com\r\n"
    "To: orders@example.com\r\n"
    f"Subject: {FILENAME_CANARY}\r\n"
    "Date: Mon, 07 Dec 2026 10:00:00 +0000\r\n"
    "Content-Type: text/plain; charset=utf-8\r\n"
    "\r\n"
    f"Please ship 4 cases of item A-100. Reference {TEXT_CANARY}.\r\n"
).encode()


def _transport(download: Callable[[], httpx.Response]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/documents/" in request.url.path:
            return download()
        if request.method == "GET":
            return httpx.Response(400, json={"statusCode": "404", "message": BODY_CANARY})
        return httpx.Response(200, json={"Key": "ok"})

    return httpx.MockTransport(handle)


def _valid_output() -> str:
    document = json.loads(output())
    document["header"]["customer_po_number"] = OUTPUT_CANARY
    return json.dumps(document)


CASES: dict[str, dict[str, Any]] = {
    "success": {"responses": [FakeResponse(_valid_output())], "code": None},
    "source_mismatch": {
        "download": lambda: httpx.Response(200, content=EML + b"tampered"),
        "code": "source_mismatch",
    },
    "storage_error_body": {
        "download": lambda: httpx.Response(
            400, json={"statusCode": "500", "error": BODY_CANARY, "message": BODY_CANARY}
        ),
        "code": "storage_unavailable",
    },
    "parse_failure": {
        "download": lambda: httpx.Response(200, content=b"%PDF-1.7 " + TEXT_CANARY.encode()),
        "code": None,  # an input code; any is fine here
        "bytes": b"%PDF-1.7 " + TEXT_CANARY.encode(),
    },
    "schema_validation_failed": {
        "responses": [FakeResponse(f'{{"x": "{OUTPUT_CANARY}"}}')] * 2,
        "code": "schema_validation_failed",
    },
    "transport_error": {
        "responses": [LLMError("llm_unavailable", detail=OUTPUT_CANARY)],
        "code": "llm_unavailable",
    },
    "fenced_out": {
        "responses": [FakeResponse(_valid_output())],
        "fence": [True, False],
        "code": "fenced",
    },
}


@pytest.mark.parametrize("case", list(CASES))
async def test_no_canary_reaches_a_log_line(
    case: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = CASES[case]
    data = spec.get("bytes", EML)
    sha = hashlib.sha256(data).hexdigest()
    claim = Claim(uuid4(), uuid4(), uuid4(), "extract_document", uuid4(), "w-1")
    stream = io.StringIO()
    configure_logging(stream=stream)

    async def read(_engine: Any, _claim: Any) -> tuple[str, str, bool]:
        return source_path(claim.org_id, claim.document_id), sha, False

    async def started(_engine: Any, _claim: Any) -> None:
        return None

    import app.worker as worker_package

    monkeypatch.setattr(worker_package, "start", started)
    monkeypatch.setattr(step_module, "_read", read)
    download = spec.get("download", lambda: httpx.Response(200, content=data))
    storage = WorkerStorage.create(
        "http://storage.test", SecretStr("sb_secret_" + "logtest"), transport=_transport(download)
    )
    world = World(fence=spec.get("fence", [True]))
    deps = ExtractDeps(
        storage=storage,
        llm=FakeLLMClient(spec.get("responses", [])),
        pipeline=PIPELINE,
        limit_usd=Decimal(5),
        max_retries=2,
    )
    try:
        outcome = await _run_step(
            world,  # type: ignore[arg-type]
            claim,
            {"extract_document": make_extract_step(deps)},
        )
    finally:
        await storage.aclose()

    if spec["code"] == "fenced":
        assert outcome is None
    elif spec["code"] is not None:
        assert outcome is not None and outcome.code == spec["code"]
    elif case == "success":
        assert outcome is not None and outcome.code is None and outcome.extra is not None
    else:
        assert outcome is not None and outcome.code not in (None, "internal_error")
    out, err = capsys.readouterr()
    logs = stream.getvalue() + out + err
    for canary in (FILENAME_CANARY, sha, TEXT_CANARY, OUTPUT_CANARY, BODY_CANARY):
        assert canary not in logs, (case, canary)
