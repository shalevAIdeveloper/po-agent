"""An eval case on disk: where it is, whether it is private, and its validated files.

A case is `fixtures/<case>/` with exactly one `source.*`, an `expected.json` that
validates as `po_extraction.v1`, and a `meta.json` that validates as `CaseMeta`
(`synthetic: true`). A private case (`fixtures/private/`, a real PO) may have no
`meta.json`: it is then scored with nothing excluded and the tag `private`.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from app.extraction.schema import PurchaseOrderExtraction
from app.llm.fake import TooLargeError, read_capped
from evals.generate.meta import CaseMeta, check_line_paths

EXPECTED_NAME: Final = "expected.json"
META_NAME: Final = "meta.json"
SOURCE_GLOB: Final = "source.*"
FIXTURE_SET_VERSION: Final = 1
# expected.json of the longest committed case is about 40 KB.
MAX_JSON_BYTES: Final = 5 * 1024 * 1024


@dataclass(frozen=True)
class Case:
    name: str
    path: Path
    private: bool


@dataclass(frozen=True)
class LoadedCase:
    case: Case
    source: Path
    meta: CaseMeta | None
    expected: PurchaseOrderExtraction = field(repr=False)


class CaseFileError(Exception):
    """A case's expected.json or meta.json is unusable. Fixed text only."""


def sources(case: Case) -> list[Path]:
    return [p for p in case.path.glob(SOURCE_GLOB) if p.is_file()]


def _read_capped(path: Path) -> bytes:
    """The file's bytes, read once and at most `MAX_JSON_BYTES` (`sec` L, delta L)."""
    try:
        return read_capped(path, MAX_JSON_BYTES)
    except TooLargeError:
        raise CaseFileError("expected.json or meta.json too large") from None


def load(case: Case, root: Path) -> LoadedCase:
    """The case's files, validated. `root`: the resolved fixtures root every file must
    resolve inside (the structural check already ran: one source, an expected.json)."""
    (source,) = sources(case)
    meta_path = case.path / META_NAME
    try:
        expected = PurchaseOrderExtraction.model_validate_json(
            _read_capped(case.path / EXPECTED_NAME)
        )
        meta: CaseMeta | None = None
        if meta_path.exists() or not case.private:
            if not meta_path.is_file() or not meta_path.resolve().is_relative_to(root):
                raise CaseFileError("no usable meta.json")
            meta = CaseMeta.model_validate_json(_read_capped(meta_path))
            check_line_paths(meta, len(expected.lines))
    except (OSError, ValidationError, ValueError):
        # Pydantic errors quote the input: never shown.
        raise CaseFileError("invalid expected.json or meta.json") from None
    return LoadedCase(case=case, source=source, meta=meta, expected=expected)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fixture_set_sha256(cases: Iterable[LoadedCase]) -> str:
    """One hash over every case: its name and the SHA-256 of its source, expected.json
    and meta.json, sorted by name. Any change to what is scored changes it."""
    entries = []
    for loaded in sorted(cases, key=lambda c: c.case.name):
        meta_path = loaded.case.path / META_NAME
        entries.append(
            {
                "name": loaded.case.name,
                "source": [loaded.source.name, _sha256(loaded.source)],
                "expected": _sha256(loaded.case.path / EXPECTED_NAME),
                "meta": _sha256(meta_path) if meta_path.is_file() else None,
            }
        )
    payload = {"v": FIXTURE_SET_VERSION, "cases": entries}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
