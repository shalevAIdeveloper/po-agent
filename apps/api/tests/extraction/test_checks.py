"""Flag-only checks after the model call: `run_checks` and how the extractors use it
(docs/plans/m1-extraction-checks.md D1, D4)."""

import json
from typing import Any

import pytest
import structlog

from app.extraction import checks
from app.extraction.extract import PO_MARKERS, DocumentInput, ExtractionSettings, extract_po
from app.extraction.grounding import ExtractionWarning, WarningCode
from app.extraction.schema import PurchaseOrderExtraction
from app.llm.fake import FakeLLMClient, FakeResponse
from tests.extraction.test_schema import a_document, a_line
from tests.extraction.test_spreadsheet import STANDARD, mapped
from tests.extraction.test_spreadsheet import run as run_sheet
from tests.llm.helpers import fake_image

SETTINGS = ExtractionSettings(model="claude-sonnet-5-5", max_output_tokens=4000, effort="medium")
SALT = b"tests: document_id salt 32 bytes"
SOURCE = "PO 4500012345\n1  00123-A  Widget, blue  12 CS  $1,234.50\n"
PNG = fake_image(b"\x89PNG fake")
NOT_VERIFIED = ("not_verified_against_source", "document")

NEW_CODES = (
    "raw_text_not_found",
    "line_ungrounded",
    "extended_price_mismatch",
    "order_total_mismatch",
    "not_verified_against_source",
    "suspected_injection",
    "check_failed",
)


def answer(**overrides: Any) -> str:
    document = a_document(**overrides)
    document["header"]["customer_po_number"] = "4500012345"
    return json.dumps(document)


def extraction(**overrides: Any) -> PurchaseOrderExtraction:
    return PurchaseOrderExtraction.model_validate_json(answer(**overrides))


async def run(document: DocumentInput, *responses: FakeResponse) -> Any:
    client = FakeLLMClient(responses or [FakeResponse(answer())])
    return await extract_po(client, document, SETTINGS, salt=SALT)


def pairs(warnings: tuple[ExtractionWarning, ...]) -> list[tuple[str, str]]:
    return [(w.code, w.path) for w in warnings]


def test_the_new_codes_exist() -> None:
    assert set(NEW_CODES) <= set(WarningCode.__args__)  # type: ignore[attr-defined]


# --- (3) the unverified marker ---------------------------------------------------------


@pytest.mark.parametrize("text", [None, "  \n "])
async def test_image_only_input_is_marked_not_verified_once(text: str | None) -> None:
    result = await run(DocumentInput(text=text, images=(PNG,)))

    assert result.status == "extracted"
    assert result.grounding_checked is False
    assert pairs(result.warnings) == [NOT_VERIFIED]
    assert result.warnings[0].details is None


async def test_a_text_input_has_no_marker() -> None:
    result = await run(DocumentInput(text=SOURCE))

    assert result.grounding_checked is True
    assert pairs(result.warnings) == []


async def test_a_grounding_crash_is_marked_not_verified_and_keeps_the_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_args: object) -> None:
        raise ArithmeticError("boom 00123-A")

    monkeypatch.setattr(checks, "check_grounding", boom)
    with structlog.testing.capture_logs() as logs:
        result = await run(DocumentInput(text=SOURCE))

    assert result.status == "extracted"
    assert result.extraction is not None
    assert result.grounding_checked is False
    assert pairs(result.warnings) == [NOT_VERIFIED]
    assert len(result.calls) == 1
    [failed] = [line for line in logs if line["event"] == "extraction.grounding_failed"]
    assert failed["error_type"] == "ArithmeticError"
    assert "00123-A" not in repr(logs)


async def test_a_failed_extraction_has_no_marker() -> None:
    result = await run(
        DocumentInput(text=None, images=(PNG,)), FakeResponse(None, stop_reason="refusal")
    )

    assert result.status == "failed"
    assert result.warnings == ()


async def test_a_sheet_has_no_marker() -> None:
    result = await run_sheet(STANDARD, FakeResponse(mapped()))

    assert result.grounding_checked is True
    assert "not_verified_against_source" not in [w.code for w in result.warnings]


def test_run_checks_without_text_skips_the_text_checks() -> None:
    found, grounded = checks.run_checks(
        extraction(lines=[a_line(customer_part_number="ZZ-999")]), None, PO_MARKERS
    )

    assert grounded is False
    assert pairs(found) == [NOT_VERIFIED]


def test_run_checks_with_text_grounds_first() -> None:
    found, grounded = checks.run_checks(
        extraction(lines=[a_line(customer_part_number="ZZ-999")]), SOURCE, PO_MARKERS
    )

    assert grounded is True
    assert pairs(found) == [("ungrounded", "lines.0.customer_part_number")]
