"""The parsed-document dispatch shared by the worker and the evals (M1 PR 7 T6, Q-PR7-7)."""

import asyncio
import dataclasses
from typing import Any

import pytest

from app.extraction import pipeline
from app.extraction.extract import DocumentInput, ExtractionSettings
from app.extraction.pipeline import PipelineSettings, extract_parsed
from app.llm.fake import FakeLLMClient, FakeResponse
from tests.evals.replay_support import RUN_SETTINGS, oracle_answer
from tests.evals.support import parsed

_SETTINGS = RUN_SETTINGS.pipeline()


def _spy(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any, Any]]:
    seen: list[tuple[str, Any, Any]] = []

    async def fake_po(
        client: Any, document: DocumentInput, settings: ExtractionSettings, *, salt: Any
    ) -> str:
        seen.append(("extract_po", document, (settings, salt)))
        return "po"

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
    assert request.prompt_version == "extract_po/v1"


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
