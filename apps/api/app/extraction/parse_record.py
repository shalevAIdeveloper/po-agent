"""The parse record `parse.v1` (M1 PR 14 plan D3, Q-PR14-10, Q-PR14-11; ADR 0014, OD13).

What the model read, stored before the first call at `<org>/<doc>/parse.v1.json` in the
private `parses` bucket, so a reviewer (M3, M3-SOURCE) can see the exact text, including
what a person wouldn't see. Document content: never logged.

Contents: the document's SHA-256, its kind, its printed page count (PDF and images only),
the text as the model read it, the table cells as read (sheet row numbers and column
letters), the EML's display-only claims and the input warnings. No images (M3 renders the
original) and nothing from the model.

Canonical JSON (sorted keys, compact, UTF-8), so the same parse gives the same bytes and
"kept if the same" (ADR 0014) is byte-stable.
"""

import json
from typing import Final

from app.extraction.column_mapping import column_letter
from app.extraction.inputs import ParsedDocument
from app.extraction.inputs.limits import MAX_FILE_BYTES

SCHEMA: Final = "parse.v1"
# The `parses` bucket's limits (`*_parses_bucket.sql`, pinned by test_migration_constants).
PARSE_RECORD_MIME: Final = "application/json"
PARSE_RECORD_MAX_BYTES: Final = MAX_FILE_BYTES
# Kinds with printed pages (Q-PR14-11); an email or a sheet has none.
PAGED_KINDS: Final = frozenset({"pdf", "png", "jpeg"})


class ParseRecordTooLargeError(Exception):
    """Over the bucket's limit: can't happen within the parse caps (tested); internal_error."""


def printed_page_count(parsed: ParsedDocument) -> int | None:
    return parsed.page_count if parsed.kind in PAGED_KINDS else None


def _table(parsed: ParsedDocument) -> dict[str, object] | None:
    table = parsed.table
    if table is None:
        return None
    return {
        "columns": [column_letter(number) for number in table.columns],
        "rows": [{"row": row.number, "cells": list(row.cells)} for row in table.rows],
        "other_sheets": list(table.other_sheets),
        "hidden_rows": table.hidden_rows,
        "hidden_columns": table.hidden_columns,
        "formulas_without_value": table.formulas_without_value,
    }


def build_parse_record(parsed: ParsedDocument, sha256: str) -> bytes:
    record = {
        "schema": SCHEMA,
        "sha256": sha256,
        "kind": parsed.kind,
        "page_count": printed_page_count(parsed),
        "text": parsed.text,
        "table": _table(parsed),
        "claimed_from": parsed.claimed_from,
        "claimed_date": parsed.claimed_date.isoformat() if parsed.claimed_date else None,
        "warnings": list(parsed.warnings),
    }
    data = json.dumps(
        record, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    if len(data) > PARSE_RECORD_MAX_BYTES:
        raise ParseRecordTooLargeError
    return data


def stored_sha256(data: bytes) -> str | None:
    """The `sha256` of a stored record, or None when it isn't a readable parse.v1 record
    (then it is overwritten)."""
    try:
        record = json.loads(data)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("schema") != SCHEMA:
        return None
    value = record.get("sha256")
    return value if isinstance(value, str) else None
