"""Small `po_extraction.v1` objects for the scoring and alignment tests."""

from decimal import Decimal
from typing import Any

from app.extraction.extract import PROMPT_NAME, PROMPT_VERSION, ExtractionResult
from app.extraction.grounding import ExtractionWarning
from app.extraction.schema import PurchaseOrderExtraction, PurchaseOrderLine
from app.extraction.structured_call import RecordedCall
from app.llm.types import LLMResult
from evals.generate.meta import CaseMeta

ADDRESS: dict[str, Any] = {
    "raw_text": "Fenwick Hollow Supply\n12 Quarry Lane\nMillbrook, OH 45001",
    "name": "Fenwick Hollow Supply",
    "attention": None,
    "line1": "12 Quarry Lane",
    "line2": None,
    "city": "Millbrook",
    "state": "OH",
    "postal_code": "45001",
    "country": None,
}

HEADER: dict[str, Any] = {
    "customer_name": "Fenwick Hollow Supply",
    "customer_po_number": "PO-7731",
    "po_date_raw": "11/02/2026",
    "po_date": "2026-11-02",
    "requested_ship_date_raw": None,
    "requested_ship_date": None,
    "ship_to": ADDRESS,
    "bill_to": None,
    "order_total": "120.00",
    "currency": None,
    "payment_terms": "Net 30",
    "notes": None,
}


def line(no: int | None = 1, **fields: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "raw_text": f"{no} AB-{no} Widget {no} 2 EA 5.00 10.00",
        "line_no": no,
        "line_type": "product",
        "customer_part_number": f"AB-{no}",
        "vendor_part_number": None,
        "description": f"Widget {no}",
        "qty": "2",
        "uom": "EA",
        "unit_price": "5.00",
        "price_per": None,
        "extended_price": "10.00",
        "page": 1,
        "confidence": 0.9,
    }
    data.update(fields)
    return data


def extraction(
    lines: list[dict[str, Any]] | None = None,
    *,
    document_type: str = "purchase_order",
    **header: Any,
) -> PurchaseOrderExtraction:
    return PurchaseOrderExtraction.model_validate(
        {
            "schema_version": "po_extraction.v1",
            "document_type": document_type,
            "header": {**HEADER, **header},
            "header_confidence": 0.9,
            "lines": [line(1), line(2), line(3)] if lines is None else lines,
        }
    )


def parse_line(data: dict[str, Any]) -> PurchaseOrderLine:
    return PurchaseOrderLine.model_validate(data)


def meta(**fields: Any) -> CaseMeta:
    data: dict[str, Any] = {
        "synthetic": True,
        "schema_version": "eval_case_meta.v1",
        "generator": "evals.generate",
        "generator_version": 1,
        "seed": 1,
        "input_type": "pdf",
        "group": "clean_pdf",
        "tags": ["clean_pdf", "pdf"],
        "pages": 1,
        "sender_email": "buyer@example.com",
        "received_at": "2026-11-02T09:30:00Z",
        "expected_input_warnings": [],
        "expected_extraction_warnings": [],
        "not_scored": [],
        "not_scored_reasons": {},
        "known_gap": [],
        "known_gap_raw_texts": [],
    }
    data.update(fields)
    return CaseMeta.model_validate(data)


def llm_result(
    *, cost: str | None = "0.01", latency_ms: int = 100, model: str = "test-model"
) -> LLMResult[Any]:
    return LLMResult(
        outcome="ok",
        parsed=None,
        validation_errors=(),
        raw_output=None,
        provider="fake",
        model=model,
        provider_request_id=None,
        stop_reason="end_turn",
        latency_ms=latency_ms,
        input_tokens=10,
        output_tokens=10,
        cost_usd=None if cost is None else Decimal(cost),
    )


def result(
    predicted: PurchaseOrderExtraction | None,
    *,
    warnings: tuple[ExtractionWarning, ...] = (),
    calls: tuple[RecordedCall[Any], ...] | None = None,
) -> ExtractionResult:
    if calls is None:
        calls = (RecordedCall(purpose="extract", attempt=1, result=llm_result()),)
    return ExtractionResult(
        status="failed" if predicted is None else "extracted",
        extraction=predicted,
        error_code="llm_refusal" if predicted is None else None,
        warnings=warnings,
        calls=calls,
        prompt_version=f"{PROMPT_NAME}/v{PROMPT_VERSION}",
        prompt_sha256="0" * 64,
        grounding_checked=predicted is not None,
    )


# Non-null truths in the default extraction: 6 header fields + 6 ship_to parts (bill_to
# is null); each line 9 of its 11 scored fields (vendor_part_number, price_per null).
HEADER_SCORED = 6 + 6
HEADER_NULL = 4 + 3 + 9
LINE_SCORED = 9
LINE_NULL = 2
