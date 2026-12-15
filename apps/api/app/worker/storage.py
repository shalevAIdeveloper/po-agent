"""The worker's storage access (PR 14 plan D2, D2a, D3).

Only the worker reaches storage with SUPABASE_SECRET_KEY (ADR 0013, P4; dev only), and
only at two paths built from a claim's ids. The API never imports this module (D2a).
The `parses` bucket's limits below are the migration's (`*_parses_bucket.sql`, pinned by
tests/db/test_migration_constants.py).
"""

from typing import Final

from app.extraction.inputs.limits import MAX_FILE_BYTES

SOURCE_BUCKET: Final = "documents"
PARSE_BUCKET: Final = "parses"
PARSE_RECORD_MIME: Final = "application/json"
PARSE_RECORD_MAX_BYTES: Final = MAX_FILE_BYTES
