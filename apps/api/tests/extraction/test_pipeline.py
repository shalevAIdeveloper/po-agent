"""The parsed-document dispatch shared by the worker and the evals (M1 PR 7 T6, Q-PR7-7)."""

import asyncio
import dataclasses
import json
from types import SimpleNamespace
from typing import Any

import pytest

from app.extraction import pipeline
from app.extraction.extract import (
    PROMPT_VERSION,
    DocumentInput,
    ExtractionResult,
    ExtractionSettings,
    extract_po,
)
from app.extraction.pipeline import PipelineSettings, extract_parsed
from app.extraction.schema import PurchaseOrderExtraction
from app.extraction.spreadsheet import extract_spreadsheet
from app.llm.fake import FakeLLMClient, FakeResponse
from tests.evals.replay_support import RUN_SETTINGS, oracle_answer
from tests.evals.support import parsed

_SETTINGS = RUN_SETTINGS.pipeline()


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, Any]]:
    seen: list[tuple[str, Any, Any]] = []

    async def fake_po(
        client: Any, document: DocumentInput, settings: ExtractionSettings, *, salt: Any
    ) -> SimpleNamespace:
        seen.append(("extract_po", document, (settings, salt)))
        return SimpleNamespace(status="failed", extraction=None)

    async def fake_sheet(client: Any, table: Any, settings: ExtractionSettings, **kw: Any) -> str:
        seen.append(("extract_spreadsheet", kw["input_warnings"], settings))
        return "sheet"

    monkeypatch.setattr(pipeline, "extract_po", fake_po)
    monkeypatch.setattr(pipeline, "extract_spreadsheet", fake_sheet)
    return seen


def test_a_sheet_goes_to_extract_spreadsheet_with_the_mapping_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _spy(monkeypatch)
    sheet = dataclasses.replace(parsed("csv_cp1252_guessed"))

    asyncio.run(extract_parsed(FakeLLMClient(), sheet, _SETTINGS))

    assert seen == [("extract_spreadsheet", ("encoding_guessed",), _SETTINGS.mapping)]


@pytest.mark.parametrize("name", ["pdf_grid_basic", "scan_png_screenshot", "eml_free_text"])
def test_everything_else_goes_to_extract_po_with_to_document_input(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _spy(monkeypatch)
    document = parsed(name)

    asyncio.run(extract_parsed(FakeLLMClient(), document, _SETTINGS))

    ((kind, given, (settings, salt)),) = seen
    assert kind == "extract_po"
    assert settings == _SETTINGS.extraction
    assert salt == _SETTINGS.document_salt  # the evals' constant here (M1 PR 9b)
    assert given == document.to_document_input()


def test_unset_salt_reaches_extract_po_as_none(monkeypatch: pytest.MonkeyPatch) -> None:
    # None: extract_po draws a fresh random salt (production).
    seen = _spy(monkeypatch)
    unsalted = dataclasses.replace(_SETTINGS, document_salt=None)

    asyncio.run(extract_parsed(FakeLLMClient(), parsed("pdf_grid_basic"), unsalted))

    ((_kind, _given, (_settings, salt)),) = seen
    assert salt is None


def test_an_email_keeps_only_its_claimed_from_and_date_as_metadata() -> None:
    document = parsed("eml_free_text").to_document_input()
    assert document.sender_email is not None
    assert document.received_at is not None
    pdf = parsed("pdf_grid_basic").to_document_input()
    assert pdf.sender_email is None and pdf.received_at is None


def test_the_parsers_warnings_reach_the_sheet_warnings() -> None:
    # A sheet warning the parser raised without a usable name still shows (PR 5).
    name = "csv_semicolon_delimiter"
    sheet = dataclasses.replace(parsed(name), warnings=("other_sheets_ignored",))
    client = FakeLLMClient([FakeResponse(raw_output=oracle_answer(name))])

    result = asyncio.run(extract_parsed(client, sheet, _SETTINGS))

    assert result.status == "extracted"
    assert "other_sheets_ignored" in [w.code for w in result.warnings]
    (request,) = client.requests
    assert request.model == "claude-test-map"
    assert request.prompt_version == "map_columns/v1"


def test_a_document_uses_the_extraction_model() -> None:
    name = "eml_plain_inline_table"
    client = FakeLLMClient([FakeResponse(raw_output=oracle_answer(name))])
    settings = PipelineSettings(
        extraction=ExtractionSettings(model="m-extract", max_output_tokens=100, effort="low"),
        mapping=ExtractionSettings(model="m-map", max_output_tokens=50, effort=None),
    )

    result = asyncio.run(extract_parsed(client, parsed(name), settings))

    assert result.status == "extracted"
    (request,) = client.requests
    assert (request.model, request.max_output_tokens, request.effort) == ("m-extract", 100, "low")
    assert request.prompt_version == f"extract_po/v{PROMPT_VERSION}"


def test_pipeline_settings_come_from_the_app_settings() -> None:
    from app.config import Settings
    from app.extraction.pipeline import pipeline_settings

    settings = Settings(
        _env_file=None,
        llm_extraction_model="m-extract",
        llm_mapping_model="m-map",
        llm_max_output_tokens=9000,
        llm_effort="low",
    )

    result = pipeline_settings(settings)

    assert result == PipelineSettings(
        extraction=ExtractionSettings(model="m-extract", max_output_tokens=9000, effort="low"),
        mapping=ExtractionSettings(model="m-map", max_output_tokens=4000, effort=None),
    )


@pytest.mark.parametrize(
    ("models", "detail"),
    [
        ({"llm_mapping_model": "m-map"}, "missing: LLM_EXTRACTION_MODEL"),
        ({"llm_extraction_model": "m-extract"}, "missing: LLM_MAPPING_MODEL"),
        ({}, "missing: LLM_EXTRACTION_MODEL, LLM_MAPPING_MODEL"),
    ],
)
def test_pipeline_settings_need_both_models(models: dict[str, str], detail: str) -> None:
    from app.config import Settings
    from app.extraction.pipeline import pipeline_settings
    from app.llm.errors import LLMError

    with pytest.raises(LLMError) as caught:
        pipeline_settings(Settings(_env_file=None, **models))  # type: ignore[arg-type]

    assert (caught.value.code, caught.value.detail) == ("llm_config", detail)


# --- D8: an email has no pages (M1 extraction-checks T1) -----------------------------------


def _with_pages(name: str, pages: list[int | None]) -> str:
    """The case's truth as a model answer, each line's `page` set from `pages` (cycled)."""
    data = json.loads(oracle_answer(name))
    for index, line in enumerate(data["lines"]):
        line["page"] = pages[index % len(pages)]
    return json.dumps(data)


def _run(name: str, answers: list[FakeResponse]) -> ExtractionResult:
    client = FakeLLMClient(answers)
    return asyncio.run(extract_parsed(client, parsed(name), _SETTINGS))


def _run_direct(name: str, answers: list[FakeResponse]) -> ExtractionResult:
    """`extract_po` / `extract_spreadsheet` without the pipeline's email step."""
    document = parsed(name)
    client = FakeLLMClient(answers)
    if document.table is not None:
        return asyncio.run(
            extract_spreadsheet(
                client, document.table, _SETTINGS.mapping, input_warnings=document.warnings
            )
        )
    return asyncio.run(
        extract_po(
            client,
            document.to_document_input(),
            _SETTINGS.extraction,
            salt=_SETTINGS.document_salt,
        )
    )


def _without_page(result: ExtractionResult) -> dict[str, Any]:
    assert result.extraction is not None
    data = result.extraction.model_dump(mode="json")
    for line in data["lines"]:
        line.pop("page")
    return data


def test_an_email_extraction_has_no_pages() -> None:
    name = "eml_plain_inline_table"
    answer = [FakeResponse(raw_output=_with_pages(name, [1, 3]))]

    result = _run(name, answer)
    direct = _run_direct(name, answer)

    assert result.status == "extracted" and result.extraction is not None
    assert direct.extraction is not None
    assert [line.page for line in direct.extraction.lines][:2] == [1, 3]
    assert len(result.extraction.lines) >= 2
    assert all(line.page is None for line in result.extraction.lines)
    # Every other field, the warnings and the audit trail are unchanged.
    assert _without_page(result) == _without_page(direct)
    assert result.warnings == direct.warnings
    assert result.calls == direct.calls
    (call,) = result.calls
    assert call.result.parsed is not None
    assert [line.page for line in call.result.parsed.lines][:2] == [1, 3]  # the model's answer
    for attribute in (
        "status",
        "error_code",
        "prompt_version",
        "prompt_sha256",
        "grounding_checked",
        "sources",
    ):
        assert getattr(result, attribute) == getattr(direct, attribute), attribute


def test_an_email_whose_pages_are_already_null_is_unchanged() -> None:
    name = "eml_free_text"
    answer = [FakeResponse(raw_output=_with_pages(name, [None]))]

    assert _run(name, answer) == _run_direct(name, answer)


@pytest.mark.parametrize(
    ("name", "pages"),
    [
        ("pdf_grid_basic", [2]),
        ("pdf_multipage_continued", [1, 2]),
        ("scan_png_screenshot", [1]),
        ("scan_jpg_phone_photo", [1]),
    ],
)
def test_other_documents_keep_their_pages(
    name: str, pages: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    answer = FakeResponse(raw_output=_with_pages(name, pages))
    kept: list[ExtractionResult] = []
    real = pipeline.extract_po

    async def spy(*args: Any, **kwargs: Any) -> ExtractionResult:
        kept.append(await real(*args, **kwargs))
        return kept[-1]

    monkeypatch.setattr(pipeline, "extract_po", spy)

    result = _run(name, [answer])

    assert result is kept[0]  # the same object: nothing is rebuilt
    assert result.extraction is not None
    assert [line.page for line in result.extraction.lines][: len(pages)] == pages


def test_a_sheet_is_unchanged() -> None:
    name = "csv_semicolon_delimiter"
    answer = [FakeResponse(raw_output=oracle_answer(name))]

    result = _run(name, answer)

    assert result == _run_direct(name, answer)
    assert result.extraction is not None
    assert all(line.page is None for line in result.extraction.lines)


def test_a_failed_email_is_unchanged() -> None:
    answer = [FakeResponse(raw_output=None, stop_reason="refusal")]

    result = _run("eml_free_text", answer)

    assert result.status == "failed"
    assert result == _run_direct("eml_free_text", answer)


def test_an_email_that_is_not_a_po_is_unchanged() -> None:
    data = json.loads(oracle_answer("eml_free_text"))
    data["document_type"] = "not_a_po"
    data["lines"] = []
    answer = [FakeResponse(raw_output=json.dumps(data))]

    result = _run("eml_free_text", answer)

    assert result.status == "extracted"
    assert result == _run_direct("eml_free_text", answer)


def test_without_pages_is_idempotent_and_touches_only_page() -> None:
    data = json.loads(_with_pages("eml_plain_inline_table", [2]))
    extraction = PurchaseOrderExtraction.model_validate(data)

    once = pipeline.without_pages(extraction)

    assert pipeline.without_pages(once) == once
    expected = extraction.model_dump(mode="json")
    for line in expected["lines"]:
        line["page"] = None
    assert once.model_dump(mode="json") == expected


def test_a_failing_page_step_returns_the_result_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `sec` L3: the page step runs after the paid call; it must never lose it.
    import structlog

    name = "eml_plain_inline_table"
    answer = [FakeResponse(raw_output=_with_pages(name, [1, 3]))]
    direct = _run_direct(name, answer)

    def boom(_extraction: object) -> None:
        raise ValueError("ZQX-PAGE-MARKER")

    monkeypatch.setattr(pipeline, "without_pages", boom)
    with structlog.testing.capture_logs() as logs:
        result = _run(name, answer)

    assert result == direct  # pages as the model gave them, warnings and calls kept
    assert len(result.calls) == 1
    [failed] = [line for line in logs if line["event"] == "extraction.page_step_failed"]
    assert failed["error_type"] == "ValueError"
    assert "ZQX-PAGE-MARKER" not in repr(logs)


def test_without_pages_does_not_revalidate(monkeypatch: pytest.MonkeyPatch) -> None:
    # `sec` L3: a copy with page null, never a second validation that could fail.
    extraction = PurchaseOrderExtraction.model_validate(
        json.loads(_with_pages("eml_plain_inline_table", [2]))
    )

    def no_validation(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("re-validated")

    monkeypatch.setattr(PurchaseOrderExtraction, "model_validate", no_validation)
    copied = pipeline.without_pages(extraction)

    assert all(line.page is None for line in copied.lines)
    assert extraction.lines[0].page == 2  # the original is untouched
