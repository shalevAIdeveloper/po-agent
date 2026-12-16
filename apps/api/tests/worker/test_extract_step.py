"""The extract_document step with fakes around it (M1 PR 14 plan D3, D6; criteria 1-4, 8).

Storage, parsing, the DB read and the extraction are replaced; the real stack runs in
test_extract_integration.py.
"""

import hashlib
import json
from dataclasses import dataclass, field, replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, ClassVar
from uuid import UUID, uuid4

import pytest

from app.extraction.extract import ExtractionResult, ExtractionSettings
from app.extraction.inputs import ParsedDocument
from app.extraction.inputs.errors import InputError
from app.extraction.parse_record import build_parse_record
from app.extraction.pipeline import PipelineSettings
from app.extraction.structured_call import ExtractionCallError, RecordedCall
from app.llm.errors import LLMError
from app.llm.fake import FakeLLMClient
from app.llm.types import ValidationIssue
from app.worker import extraction_store as store
from app.worker.calls import SpendLimitError
from app.worker.errors import JobError
from app.worker.queue import Claim
from app.worker.steps import extract_document as step_module
from app.worker.steps.extract_document import ExtractDeps, make_extract_step
from app.worker.storage import parse_path, source_path

EXTRACTION_ID = UUID("44444444-4444-4444-8444-444444444444")
DATA = b"%PDF-1.7 the original"
SHA = hashlib.sha256(DATA).hexdigest()
SETTINGS = ExtractionSettings(model="claude-sonnet-5-5", max_output_tokens=4000, effort="medium")
PIPELINE = PipelineSettings(extraction=SETTINGS, mapping=SETTINGS)
PARSED = ParsedDocument(kind="pdf", text="PO 1", images=(), page_count=2, warnings=())


@dataclass
class Storage:
    stored: bytes | None = None
    calls: list[str] = field(default_factory=list)
    put: list[bytes] = field(default_factory=list)

    async def download_original(self, **kwargs: Any) -> bytes:
        self.calls.append("download")
        self.download_kwargs = kwargs
        return DATA

    async def get_parse_record(self, **_kwargs: Any) -> bytes | None:
        self.calls.append("get_parse")
        return self.stored

    async def put_parse_record(self, *, data: bytes, **_kwargs: Any) -> None:
        self.calls.append("put_parse")
        self.put.append(data)


class Client:
    """Stands in for PersistingLLMClient: records how it was built."""

    built: ClassVar[list["Client"]] = []

    def __init__(self, inner: Any, engine: Any, claim: Claim, **kwargs: Any) -> None:
        self.inner, self.claim, self.kwargs = inner, claim, kwargs
        self.extraction_id: UUID | None = EXTRACTION_ID
        self.last_prompt_version: str | None = "extract_po/v2"
        self.last_prompt_sha256: str | None = "c" * 64
        Client.built.append(self)


@dataclass
class World:
    storage: Storage = field(default_factory=Storage)
    done: bool = False
    parse: Any = PARSED  # a ParsedDocument, or an exception to raise
    extract: Any = None  # an ExtractionResult, or an exception to raise
    no_extraction: bool = False
    events: list[str] = field(default_factory=list)
    extracted_with: list[tuple[Any, ParsedDocument, PipelineSettings]] = field(default_factory=list)


def _call(raw: str = '{"x": 1}', issues: tuple[ValidationIssue, ...] = ()) -> RecordedCall[Any]:
    result = SimpleNamespace(model="claude-sonnet-5-5", raw_output=raw, validation_errors=issues)
    return RecordedCall(purpose="extract", attempt=1, result=result)  # type: ignore[arg-type]


def _result(status: str = "extracted", **overrides: Any) -> ExtractionResult:
    values: dict[str, Any] = {
        "status": status,
        "extraction": SimpleNamespace(model_dump=lambda mode: {"schema_version": "v"})
        if status == "extracted"
        else None,
        "error_code": None if status == "extracted" else "schema_validation_failed",
        "warnings": (),
        "calls": (_call(),),
        "prompt_version": "extract_po/v2",
        "prompt_sha256": "c" * 64,
        "grounding_checked": True,
    }
    values.update(overrides)
    return ExtractionResult(**values)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    world = World(extract=_result())
    Client.built = []

    async def read(_engine: Any, claim: Claim) -> tuple[str, str, bool]:
        world.events.append("read")
        return source_path(claim.org_id, claim.document_id), SHA, world.done

    def parse(data: bytes) -> ParsedDocument:
        world.events.append("parse")
        assert data == DATA
        if isinstance(world.parse, BaseException):
            raise world.parse
        return world.parse  # type: ignore[no-any-return]

    async def extract(client: Any, parsed: ParsedDocument, pipeline: PipelineSettings) -> Any:
        world.events.append("extract")
        world.extracted_with.append((client, parsed, pipeline))
        if world.no_extraction:
            client.extraction_id = None
        if isinstance(world.extract, BaseException):
            raise world.extract
        return world.extract

    monkeypatch.setattr(step_module, "_read", read)
    monkeypatch.setattr(step_module, "parse_isolated", parse)
    monkeypatch.setattr(step_module, "PersistingLLMClient", Client)
    monkeypatch.setattr(step_module, "extract_parsed", extract)
    return world


def _claim() -> Claim:
    return Claim(uuid4(), uuid4(), uuid4(), "extract_document", uuid4(), "w-1")


async def _run(world: World, claim: Claim | None = None, **deps: Any) -> Any:
    values: dict[str, Any] = {
        "storage": world.storage,
        "llm": FakeLLMClient(),
        "pipeline": PIPELINE,
        "limit_usd": Decimal(5),
        "max_retries": 2,
    }
    values.update(deps)
    return await make_extract_step(ExtractDeps(**values))(object(), claim or _claim())  # type: ignore[arg-type]


class _Session:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, dict[str, object]]] = []

    async def execute(self, statement: Any, params: dict[str, object]) -> Any:
        self.calls.append((statement, params))
        return SimpleNamespace(rowcount=1)


async def _end(outcome: Any, session: _Session) -> None:
    hook = outcome.extra  # the Outcome's end-of-run hook, run as the queue would
    await hook(session)


async def _hook_statements(outcome: Any) -> list[Any]:
    session = _Session()
    await _end(outcome, session)
    return [statement for statement, _ in session.calls]


# ===== order and idempotency =====
async def test_read_download_parse_record_then_extract(world: World) -> None:
    claim = _claim()
    outcome = await _run(world, claim)

    assert world.events == ["read", "parse", "extract"]
    assert world.storage.calls == ["download", "get_parse", "put_parse"]
    assert world.storage.download_kwargs == {
        "org_id": claim.org_id,
        "document_id": claim.document_id,
        "storage_path": source_path(claim.org_id, claim.document_id),
        "sha256": SHA,
    }
    assert outcome.code is None
    assert await _hook_statements(outcome) == [
        store.HOOK_EXTRACTION_SUCCEEDED,
        store.HOOK_DOCUMENT_EXTRACTED,
    ]


async def test_a_succeeded_extraction_only_marks_the_document_extracted(world: World) -> None:
    world.done = True
    outcome = await _run(world)

    assert world.events == ["read"]
    assert world.storage.calls == []
    assert outcome.code is None
    assert await _hook_statements(outcome) == [store.HOOK_DOCUMENT_EXTRACTED]


async def test_a_download_failure_propagates_before_parsing(world: World) -> None:
    async def refused(**_kwargs: Any) -> bytes:
        raise JobError("source_mismatch")

    world.storage.download_original = refused  # type: ignore[method-assign]
    with pytest.raises(JobError):
        await _run(world)
    assert world.events == ["read"]


async def test_an_input_error_is_its_code_with_no_call(world: World) -> None:
    world.parse = InputError("encrypted_pdf")
    outcome = await _run(world)

    assert (outcome.code, outcome.extra) == ("encrypted_pdf", None)
    assert world.events == ["read", "parse"]
    assert world.storage.calls == ["download"]  # no record, no extraction row


# ===== the parse record: keep or overwrite (D3) =====
async def test_the_same_record_is_kept(world: World) -> None:
    world.storage.stored = build_parse_record(PARSED, SHA)
    await _run(world)
    assert world.storage.calls == ["download", "get_parse"]


@pytest.mark.parametrize(
    "stored",
    [
        None,
        b"not json",
        json.dumps({"schema": "parse.v1", "sha256": "0" * 64}).encode(),
        json.dumps({"schema": "parse.v0", "sha256": SHA}).encode(),
        # The same file read by an older parser: same sha256, other text (`sec` L-4).
        build_parse_record(replace(PARSED, text="PO 1 (old parser)"), SHA),
    ],
)
async def test_an_absent_unreadable_or_other_record_is_written(
    world: World, stored: bytes | None
) -> None:
    world.storage.stored = stored
    await _run(world)
    assert world.storage.put == [build_parse_record(PARSED, SHA)]


async def test_an_oversized_record_is_internal_error_before_any_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.extraction.parse_record import ParseRecordTooLargeError

    def too_large(*_args: Any) -> bytes:
        raise ParseRecordTooLargeError

    monkeypatch.setattr(step_module, "build_parse_record", too_large)
    outcome = await _run(world)
    assert outcome.code == "internal_error"
    assert "extract" not in world.events


# ===== the client and the pipeline =====
@pytest.mark.parametrize(("kind", "pages"), [("pdf", 2), ("png", 1), ("eml", None), ("xlsx", None)])
async def test_the_client_gets_the_parse_path_and_the_printed_pages(
    world: World, kind: str, pages: int | None
) -> None:
    world.parse = replace(PARSED, kind=kind, page_count=2 if kind == "pdf" else 1)
    claim = _claim()
    await _run(world, claim)

    (client,) = Client.built
    assert client.claim == claim
    assert client.kwargs == {
        "parse_path": parse_path(claim.org_id, claim.document_id),
        "page_count": pages,
        "limit_usd": Decimal(5),
        "max_retries": 2,
    }


async def test_the_parsed_document_itself_reaches_the_pipeline(world: World) -> None:
    # M1-SHEET-INPUTWARN: extract_parsed passes ParsedDocument.warnings on; the step must
    # hand it the parsed document as it came back, warnings included.
    world.parse = replace(PARSED, warnings=("other_sheets_ignored",))
    await _run(world)
    ((client, parsed, pipeline),) = world.extracted_with
    assert parsed is world.parse and pipeline is PIPELINE and client is Client.built[0]


def test_a_fixed_salt_is_refused() -> None:
    deps = ExtractDeps(
        storage=Storage(),  # type: ignore[arg-type]
        llm=FakeLLMClient(),
        pipeline=replace(PIPELINE, document_salt=b"fixed"),
        limit_usd=Decimal(5),
        max_retries=2,
    )
    with pytest.raises(ValueError):
        make_extract_step(deps)


# ===== mapping the result (D6 step 8) =====
async def test_a_failed_result_is_its_code_with_the_details(world: World) -> None:
    issue = ValidationIssue("lines[0].qty", "missing", "Field required")
    world.extract = _result("failed", calls=(_call(issues=(issue,)),))
    outcome = await _run(world)

    assert outcome.code == "schema_validation_failed"
    session = _Session()
    await _end(outcome, session)
    ((statement, params),) = session.calls
    assert statement is store.HOOK_EXTRACTION_FAILED_DETAILS
    assert params["extraction"] == EXTRACTION_ID
    assert json.loads(params["validation_errors"]) == [  # type: ignore[arg-type]
        {"path": "lines[0].qty", "type": "missing", "message": "Field required"}
    ]


async def test_a_call_error_keeps_the_billed_calls_details(world: World) -> None:
    world.extract = ExtractionCallError(LLMError("llm_timeout"), (_call(raw="partial"),))
    outcome = await _run(world)

    assert outcome.code == "llm_timeout"
    session = _Session()
    await _end(outcome, session)
    ((statement, params),) = session.calls
    assert statement is store.HOOK_EXTRACTION_FAILED_DETAILS
    assert (params["prompt_version"], params["prompt_sha256"]) == ("extract_po/v2", "c" * 64)
    assert params["raw_output"] == "partial"
    assert params["grounding_checked"] is None


async def test_a_call_error_before_any_extraction_row_has_no_hook(world: World) -> None:
    world.extract = ExtractionCallError(LLMError("llm_auth"), ())
    world.no_extraction = True
    outcome = await _run(world)
    assert (outcome.code, outcome.extra) == ("llm_auth", None)


async def test_the_spend_cap_defers_with_no_hook(world: World) -> None:
    world.extract = SpendLimitError()
    outcome = await _run(world)
    assert (outcome.code, outcome.extra) == ("spend_limit_reached", None)


async def test_a_result_with_no_call_is_internal_error(world: World) -> None:
    world.no_extraction = True
    outcome = await _run(world)
    assert (outcome.code, outcome.extra) == ("internal_error", None)


async def test_a_failed_result_without_a_code_is_internal_error(world: World) -> None:
    world.extract = _result("failed", error_code=None)
    outcome = await _run(world)
    assert outcome.code == "internal_error"
    assert await _hook_statements(outcome) == [store.HOOK_EXTRACTION_FAILED_DETAILS]
