"""The parse record `parse.v1` (M1 PR 14 plan D3, Q-PR14-10, Q-PR14-11; criterion 4)."""

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from app.extraction import parse_record
from app.extraction.inputs import ParsedDocument
from app.extraction.inputs.limits import (
    MAX_TABLE_CHARS,
    MAX_TABLE_COLUMNS,
    MAX_TABLE_ROWS,
    MAX_TEXT_CHARS,
)
from app.extraction.inputs.table import SheetTable, TableRow
from app.extraction.parse_record import (
    PARSE_RECORD_MAX_BYTES,
    ParseRecordTooLargeError,
    build_parse_record,
    printed_page_count,
    stored_sha256,
)
from tests.llm.helpers import fake_image

SHA = "a" * 64


def _doc(**overrides: Any) -> ParsedDocument:
    values: dict[str, Any] = {
        "kind": "pdf",
        "text": "PO 4471\nQty 12",
        "images": (fake_image(b"IMAGE-CANARY"),),
        "page_count": 3,
        "warnings": (),
    }
    values.update(overrides)
    return ParsedDocument(**values)


def _sheet(**overrides: Any) -> ParsedDocument:
    table = SheetTable(
        columns=(1, 3, 28),
        rows=(TableRow(2, ("Widget", None, "12")), TableRow(5, ("Bolt", "x", None))),
        other_sheets=("Notes",),
        hidden_rows=1,
    )
    values: dict[str, Any] = {
        "kind": "xlsx",
        "text": None,
        "images": (),
        "page_count": 1,
        "warnings": ("other_sheets_ignored",),
        "table": table,
    }
    values.update(overrides)
    return ParsedDocument(**values)


def test_the_record_is_canonical_json_with_the_v1_fields() -> None:
    data = build_parse_record(_doc(), SHA)

    record = json.loads(data)
    assert data == json.dumps(
        record, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    assert record == {
        "schema": "parse.v1",
        "sha256": SHA,
        "kind": "pdf",
        "page_count": 3,
        "text": "PO 4471\nQty 12",
        "table": None,
        "claimed_from": None,
        "claimed_date": None,
        "warnings": [],
    }


def test_the_same_parse_gives_the_same_bytes() -> None:
    assert build_parse_record(_doc(), SHA) == build_parse_record(_doc(), SHA)
    assert build_parse_record(_doc(), SHA) != build_parse_record(_doc(text="PO 4472"), SHA)


def test_no_images_and_nothing_from_the_model() -> None:
    data = build_parse_record(_doc(), SHA)
    assert b"IMAGE-CANARY" not in data
    assert set(json.loads(data)) == {
        "schema",
        "sha256",
        "kind",
        "page_count",
        "text",
        "table",
        "claimed_from",
        "claimed_date",
        "warnings",
    }


def test_a_sheet_keeps_its_cells_rows_and_column_letters() -> None:
    record = json.loads(build_parse_record(_sheet(), SHA))

    assert record["table"] == {
        "columns": ["A", "C", "AB"],
        "rows": [
            {"row": 2, "cells": ["Widget", None, "12"]},
            {"row": 5, "cells": ["Bolt", "x", None]},
        ],
        "other_sheets": ["Notes"],
        "hidden_rows": 1,
        "hidden_columns": 0,
        "formulas_without_value": 0,
    }
    assert record["warnings"] == ["other_sheets_ignored"]  # M1-SHEET-INPUTWARN: kept
    assert record["text"] is None


def test_an_email_keeps_its_display_only_claims() -> None:
    sent = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
    record = json.loads(
        build_parse_record(
            _doc(
                kind="eml",
                images=(),
                page_count=1,
                claimed_from="buyer@example.test",
                claimed_date=sent,
                warnings=("hidden_html_text",),
            ),
            SHA,
        )
    )
    assert (record["claimed_from"], record["claimed_date"]) == (
        "buyer@example.test",
        "2026-12-01T09:30:00+00:00",
    )
    assert record["warnings"] == ["hidden_html_text"]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [("pdf", 3), ("png", 3), ("jpeg", 3), ("eml", None), ("csv", None), ("xlsx", None)],
)
def test_only_paged_kinds_have_a_page_count(kind: str, expected: int | None) -> None:
    parsed = _sheet(kind=kind, page_count=3) if kind in ("csv", "xlsx") else _doc(kind=kind)
    assert printed_page_count(parsed) == expected
    assert json.loads(build_parse_record(parsed, SHA))["page_count"] == expected


def test_the_worst_case_at_the_parse_caps_fits_the_bucket() -> None:
    # Text at its cap in 4-byte characters plus quotes that JSON escapes; a table at its
    # row and column caps whose cells hold the whole character budget as quotes.
    text = ("\U0001f600" + '"') * (MAX_TEXT_CHARS // 2)
    per_cell = MAX_TABLE_CHARS // (MAX_TABLE_ROWS * MAX_TABLE_COLUMNS) + 1
    rows = tuple(
        TableRow(n, tuple('"' * per_cell for _ in range(MAX_TABLE_COLUMNS)))
        for n in range(1, MAX_TABLE_ROWS + 1)
    )
    worst = _sheet(table=SheetTable(columns=tuple(range(1, MAX_TABLE_COLUMNS + 1)), rows=rows))
    for parsed in (_doc(text=text), worst):
        assert len(build_parse_record(parsed, SHA)) < PARSE_RECORD_MAX_BYTES // 4


def test_a_record_over_the_bucket_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parse_record, "PARSE_RECORD_MAX_BYTES", 100)
    with pytest.raises(ParseRecordTooLargeError):
        build_parse_record(_doc(text="x" * 200), SHA)


# ===== keep or overwrite (ADR 0014) =====
def test_the_stored_sha256_of_a_record() -> None:
    assert stored_sha256(build_parse_record(_doc(), SHA)) == SHA


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"not json",
        b"[]",
        b'{"sha256": "' + SHA.encode() + b'"}',  # no schema
        b'{"schema": "parse.v2", "sha256": "' + SHA.encode() + b'"}',
        b'{"schema": "parse.v1", "sha256": 7}',
        b'{"schema": "parse.v1"}',
        b"\xff\xfe",
    ],
)
def test_anything_else_reads_as_no_record(data: bytes) -> None:
    assert stored_sha256(data) is None
