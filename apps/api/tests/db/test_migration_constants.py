"""The upload limits in SQL equal `app/extraction/inputs/limits.py` (ADR 0013, 0014, `qa` 7).

The `documents` bucket row, the `documents` table check, `register_document`,
`confirm_upload` and the storage INSERT policy each repeat the six MIME types and the
20971520-byte cap as literals. These tests read the migrations (unit) and the live bucket
row (integration) and compare them with the Python constants, so the two can't drift.
The `parses` bucket (M1 PR 14) is pinned the same way to `app/worker/storage.py`.
"""

import re
from pathlib import Path
from typing import get_args

import asyncpg
import pytest

from app.extraction.inputs.detect import DocumentKind
from app.extraction.inputs.limits import ALLOWED_MIME_TYPES, MAX_FILE_BYTES, UPLOAD_MIME_BY_KIND
from app.worker.storage import PARSE_BUCKET, PARSE_RECORD_MAX_BYTES, PARSE_RECORD_MIME
from tests.integration_support import require_env

MIGRATIONS = Path(__file__).resolve().parents[4] / "supabase" / "migrations"

# Migration (by name suffix) -> (MIME lists, size literals) it must contain.
# A removed site fails as surely as a changed one.
EXPECTED_SITES: dict[str, tuple[int, int]] = {
    # documents_mime_valid, documents_size_bytes_range
    "_user_org_ids.sql": (0, 0),
    "_documents_jobs_extractions.sql": (1, 1),
    # register_document (inputs) and confirm_upload (re-check of the object's metadata)
    "_register_confirm_upload.sql": (2, 2),
    "_admin_rerun_document.sql": (0, 0),
    # the bucket row; the policy's `mimetype` list and its `size` and `contentLength` bounds
    "_documents_storage.sql": (2, 3),
    # confirm_upload(uuid, uuid, text): the same metadata re-check (M1 PR 13)
    "_upload_readback.sql": (1, 1),
}

_MIME = r"'(?:application|image|text|message)/[^']*'"
_MIME_LIST = re.compile(rf"{_MIME}(?:\s*,\s*{_MIME})*")
_MIME_LITERAL = re.compile(_MIME)
_STRING = re.compile(r"'(?:[^']|'')*'")
# Any integer literal of five or more digits is a size; only 20971520 may appear.
_BIG_NUMBER = re.compile(r"(?<![\w.])\d{5,}(?![\w.])")


def _code(sql: str) -> str:
    """The SQL without `--` comments (the files have no block comments)."""
    assert "/*" not in sql
    return re.sub(r"--[^\n]*", "", sql)


def _migration(suffix: str) -> str:
    matches = sorted(MIGRATIONS.glob(f"*{suffix}"))
    assert len(matches) == 1, f"expected exactly one migration *{suffix}, found {matches}"
    return _code(matches[0].read_text(encoding="utf-8"))


def test_upload_mime_types_cover_exactly_the_detected_kinds() -> None:
    assert set(UPLOAD_MIME_BY_KIND) == set(get_args(DocumentKind))
    assert len(ALLOWED_MIME_TYPES) == len(UPLOAD_MIME_BY_KIND) == 6
    assert MAX_FILE_BYTES == 20971520


@pytest.mark.parametrize("suffix", sorted(EXPECTED_SITES))
def test_every_mime_list_in_the_migrations_is_the_allowed_set(suffix: str) -> None:
    sql = _migration(suffix)
    lists = [match.group(0) for match in _MIME_LIST.finditer(sql)]

    for found in lists:
        literals = [literal.strip("'") for literal in _MIME_LITERAL.findall(found)]
        assert len(literals) == len(set(literals)), "a MIME type is listed twice"
        assert set(literals) == ALLOWED_MIME_TYPES
    # Every MIME literal belongs to one of these lists: no stray single type.
    assert sum(len(_MIME_LITERAL.findall(found)) for found in lists) == len(
        _MIME_LITERAL.findall(sql)
    )
    assert len(lists) == EXPECTED_SITES[suffix][0]


@pytest.mark.parametrize("suffix", sorted(EXPECTED_SITES))
def test_every_size_literal_in_the_migrations_is_the_file_cap(suffix: str) -> None:
    numbers = _BIG_NUMBER.findall(_STRING.sub("''", _migration(suffix)))

    assert all(int(number) == MAX_FILE_BYTES for number in numbers), numbers
    assert len(numbers) == EXPECTED_SITES[suffix][1]


@pytest.mark.integration
async def test_live_documents_bucket_equals_the_constants() -> None:
    conn = await asyncpg.connect(require_env("INTEGRATION_DATABASE_URL"))
    try:
        row = await conn.fetchrow(
            "select public, file_size_limit, allowed_mime_types"
            " from storage.buckets where id = 'documents'"
        )
    finally:
        await conn.close()

    assert row is not None, "bucket `documents` is missing"
    assert row["public"] is False
    assert row["file_size_limit"] == MAX_FILE_BYTES
    assert sorted(row["allowed_mime_types"]) == sorted(ALLOWED_MIME_TYPES)
    assert len(row["allowed_mime_types"]) == len(ALLOWED_MIME_TYPES)


# ===== the parses bucket (M1 PR 14, Q-PR14-2 (b); owner: private, with limits) =====
_PARSES_ROW = re.compile(
    r"insert into storage\.buckets \(id, name, public, file_size_limit, allowed_mime_types\)"
    r"\s*values \('(\w+)', '(\w+)', (\w+), (\d+), array\[([^\]]*)\]\);"
)


def test_the_parses_migration_is_the_worker_constants_and_nothing_else() -> None:
    sql = _migration("_parses_bucket.sql")
    rows = _PARSES_ROW.findall(sql)

    assert rows == [
        (PARSE_BUCKET, PARSE_BUCKET, "false", str(PARSE_RECORD_MAX_BYTES), f"'{PARSE_RECORD_MIME}'")
    ]
    # One statement only: no policy, no grant, nothing else for this bucket.
    assert sql.count(";") == 1
    assert "policy" not in sql.lower() and "grant" not in sql.lower()


@pytest.mark.integration
async def test_live_parses_bucket_equals_the_constants() -> None:
    conn = await asyncpg.connect(require_env("INTEGRATION_DATABASE_URL"))
    try:
        row = await conn.fetchrow(
            "select public, file_size_limit, allowed_mime_types from storage.buckets where id = $1",
            PARSE_BUCKET,
        )
    finally:
        await conn.close()

    assert row is not None, "bucket `parses` is missing"
    assert row["public"] is False
    assert row["file_size_limit"] == PARSE_RECORD_MAX_BYTES
    assert list(row["allowed_mime_types"]) == [PARSE_RECORD_MIME]
