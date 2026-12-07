"""Extraction core: one document in, a validated `PurchaseOrderExtraction` or a failure out.

- The prompt is `extract_po/v2` (`PROMPT_VERSION`; v1 is kept unchanged, ADR 0011).
  The document goes only into the user turn, between
  `<document>` and `</document>`; delimiter-like text inside it is neutralized, so the
  document can't close the block or open a new one (SPEC section 9, principle 3). Metadata
  (sender, received time) is untrusted too: one short line each, inside the block.
- The call and its schema retry go through `structured_call.call_with_retry` (shared with
  the spreadsheet column mapping): `invalid_output` is retried once with the sanitized
  validation errors; `refusal` and `truncated` are final; every billed call is kept as a
  `RecordedCall` (purpose `extract`, attempt 1 or 2), also on a transport error
  (`ExtractionCallError`).
- Grounding (Q16) and the other flag-only checks (`checks.run_checks`) add warnings
  after the call; they never change a value or anything sent to the model.
- The delimiter id (`document_id`) is an HMAC keyed by a salt the parse child never sees:
  by default a fresh random one per extraction (M1 PR 9b, `sec` M).
"""

import hashlib
import hmac
import json
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

import structlog

from app.extraction.checks import InjectionMarkers, run_checks
from app.extraction.grounding import ExtractionWarning
from app.extraction.schema import SCHEMA_VERSION, PurchaseOrderExtraction
from app.extraction.structured_call import (
    WITHHELD_KEY,
    ExtractionCallError,
    FailureCode,
    RecordedCall,
    call_with_retry,
    format_issues,
)
from app.llm.client import LLMClient
from app.llm.prompts import Prompt, load_prompt
from app.llm.types import ContentPart, Effort, ImagePart, StructuredRequest, TextPart

__all__ = [
    "WITHHELD_KEY",
    "DocumentInput",
    "ExtractionCallError",
    "ExtractionResult",
    "ExtractionSettings",
    "FailureCode",
    "build_content",
    "document_id",
    "extract_po",
    "format_issues",
    "neutralize",
    "new_document_salt",
]

log = structlog.get_logger("app.extraction")

PROMPT_NAME: Final = "extract_po"
DOCUMENT_ID_CHARS: Final = 32  # 128 bits
DOCUMENT_ID_VERSION: Final = 3
DOCUMENT_SALT_BYTES: Final = 32  # a fresh salt (`new_document_salt`)
MIN_DOCUMENT_SALT_BYTES: Final = 16  # the least `document_id` accepts
PROMPT_VERSION: Final = 2
MAX_EMAIL_CHARS: Final = 254
MAX_RECEIVED_AT_CHARS: Final = 64
UNKNOWN: Final = "unknown"

MAX_CODE_POINT: Final = 0x10FFFF
# Characters an attacker could put inside a delimiter to hide it from a plain match while
# a model may still read it as the delimiter: every format (Cf: zero-width, bidi, soft
# hyphen, BOM, tag characters) and space/separator (Zs/Zl/Zp) character, plus the
# combining grapheme joiner and variation selectors. Built from code points at import, so
# the source stays ASCII and the set can't silently miss a new range (`sec` M2).
_INVISIBLE_CATEGORIES: Final = frozenset({"Cf", "Zs", "Zl", "Zp"})
_EXTRA_INVISIBLE: Final = (0x034F, *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0))
_INVISIBLE: Final = "".join(
    re.escape(chr(code))
    for code in sorted(
        {
            code
            for code in range(MAX_CODE_POINT + 1)
            if unicodedata.category(chr(code)) in _INVISIBLE_CATEGORIES
        }
        | set(_EXTRA_INVISIBLE)
    )
)
# Look-alikes a model may read as "<" / "/" (fullwidth, small form, angle brackets, math).
_LESS_THAN: Final = "".join(
    re.escape(chr(code)) for code in (0x3C, 0xFF1C, 0xFE64, 0x2329, 0x27E8, 0x3008)
)
_SLASH: Final = "".join(re.escape(chr(code)) for code in (0x2F, 0xFF0F, 0x2215, 0x2044, 0x29F8))
_HASH: Final = "".join(re.escape(chr(code)) for code in (0x23, 0xFF03))
# Possessive (`*+`): never gives characters back, so matching stays linear on hostile
# input; the old `<\s*/?\s*` backtracked quadratically (`sec` H1).
_GAP: Final = f"[\\s{_INVISIBLE}]*+"
_INLINE_GAP: Final = f"[ \\t{_INVISIBLE}]*+"


def _spaced(word: str) -> str:
    """`word` with invisible characters or spaces allowed between its letters."""
    return _GAP.join(re.escape(letter) for letter in word)


def delimiter_pattern(*names: str) -> re.Pattern[str]:
    """Opening or closing tags named `names`, with look-alike and invisible tricks."""
    return re.compile(
        f"[{_LESS_THAN}]{_GAP}(?:[{_SLASH}]{_GAP})?(?:{'|'.join(_spaced(n) for n in names)})",
        re.IGNORECASE,
    )


_DELIMITER_RE: Final = delimiter_pattern("document", "metadata", "validation_errors")
_ROLE_HEADING_RE: Final = re.compile(
    f"^({_INLINE_GAP})([{_HASH}]{_INLINE_GAP}(?:[{_HASH}]{_INLINE_GAP})*+"
    "(?:system|user|assistant|retry)(?![a-z0-9_]))",
    re.IGNORECASE | re.MULTILINE,
)


def injection_markers(delimiters: re.Pattern[str]) -> InjectionMarkers:
    """What `checks` looks for as a fake delimiter or role heading: `delimiters` (the
    reading prompt's own) and this module's role headings."""
    return InjectionMarkers(delimiters=delimiters, role_heading=_ROLE_HEADING_RE)


PO_MARKERS: Final = injection_markers(_DELIMITER_RE)
# C0 controls except tab and newline, DEL, and C1 controls.
_CONTROL_RE: Final = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


@dataclass(frozen=True, slots=True)
class DocumentInput:
    """What the parsers (PR 4/5) hand over. Content never appears in a repr."""

    text: str | None = field(default=None, repr=False)  # text layer; None for image-only
    images: tuple[ImagePart, ...] = field(default=(), repr=False)
    sender_email: str | None = field(default=None, repr=False)
    received_at: datetime | None = None

    def __post_init__(self) -> None:
        if not self.has_text and not self.images:
            raise ValueError("a document needs text or images")

    @property
    def has_text(self) -> bool:
        return self.text is not None and bool(self.text.strip())


@dataclass(frozen=True, slots=True)
class ExtractionSettings:
    model: str
    max_output_tokens: int
    effort: Effort | None = "medium"  # None: not sent (the model default)


@dataclass(frozen=True, slots=True)
class ExtractionResult:
    status: Literal["extracted", "failed"]
    extraction: PurchaseOrderExtraction | None = field(repr=False)
    error_code: FailureCode | None
    warnings: tuple[ExtractionWarning, ...]
    # Every billed call, in order (`extract`, or `map_columns` for a spreadsheet).
    calls: tuple[RecordedCall[Any], ...]
    prompt_version: str
    prompt_sha256: str
    # False for image-only input or if the check failed: "no warnings" then means "not
    # checked", never "all grounded" (`sec` L2).
    grounding_checked: bool
    # Spreadsheets: the cell each header fact and address line came from (`sec` M5).
    # Beside the extraction, not in it: `po_extraction.v1` is unchanged.
    sources: tuple["ValueSource", ...] = ()


@dataclass(frozen=True, slots=True)
class ValueSource:
    """Where a value was read: a field path and a sheet cell (row number, column letter)."""

    path: str
    row: int
    column: str


def neutralize(text: str, delimiters: re.Pattern[str] = _DELIMITER_RE) -> str:
    """Document text made safe to place between our delimiters (otherwise unchanged)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _CONTROL_RE.sub("", text)
    text = delimiters.sub(lambda match: "&lt;" + match.group(0)[1:], text)
    return _ROLE_HEADING_RE.sub(lambda match: match.group(1) + "\\" + match.group(2), text)


def _metadata(value: str | None, limit: int) -> str:
    if value is None:
        return UNKNOWN
    # One line: every control/format character (newlines, bidi, zero-width) becomes a space.
    flat = "".join(" " if unicodedata.category(ch).startswith("C") else ch for ch in value)
    flat = neutralize(" ".join(flat.split()))[:limit].strip()
    return flat or UNKNOWN


def new_document_salt() -> bytes:
    """A fresh random key for `document_id`: what every extraction uses by default."""
    return secrets.token_bytes(DOCUMENT_SALT_BYTES)


def document_id(document: DocumentInput, *, salt: bytes) -> str:
    """The code in the delimiter tags: an HMAC-SHA256 of the whole input, keyed by `salt`.

    The prompt says only the closing tag carrying this code ends the document, so whoever
    can compute it before the document is fixed can forge that tag. Two inputs could:
    - the document itself, from its text: it can't contain the hash of itself (and the
      text's delimiters are neutralized anyway);
    - a compromised parse child, from an image: it claims the image identity
      (`ImagePart.content_key`, wire v3, M1 PR 9b) instead of the parent hashing the
      bytes, so with a plain hash it could pick the identity, compute the id and draw
      `</document_<id>>` into the pixels (`sec` M of PR 9b). The key closes that: the
      child never sees it (it is made after parsing, in this process), so it can't
      compute the id.

    `salt` is a fresh `new_document_salt()` per extraction in production; the evals pass
    one fixed, non-secret constant so their fingerprints are deterministic
    (`evals.recordings.EVAL_DOCUMENT_SALT`). It is never logged, stored or shown.
    """
    if not isinstance(salt, bytes) or len(salt) < MIN_DOCUMENT_SALT_BYTES:
        raise ValueError("document salt: bytes of at least 16 needed")
    received_at = None if document.received_at is None else document.received_at.isoformat()
    payload = {
        "v": DOCUMENT_ID_VERSION,
        "text": document.text,
        "images": [image.content_key() for image in document.images],
        "sender_email": document.sender_email,
        "received_at": received_at,
    }
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    digest = hmac.new(salt, canonical.encode("ascii"), hashlib.sha256).hexdigest()
    return digest[:DOCUMENT_ID_CHARS]


def build_content(
    prompt: Prompt, document: DocumentInput, *, salt: bytes
) -> tuple[ContentPart, ...]:
    received_at = None if document.received_at is None else document.received_at.isoformat()
    before, after = prompt.split(
        "User",
        "document",
        document_id=document_id(document, salt=salt),
        sender_email=_metadata(document.sender_email, MAX_EMAIL_CHARS),
        received_at=_metadata(received_at, MAX_RECEIVED_AT_CHARS),
    )
    text = neutralize(document.text) if document.has_text and document.text else ""
    if not document.images:
        return (TextPart(before + text + after),)
    lead = before + text + ("\n" if text else "")
    return (TextPart(lead), *document.images, TextPart(after))


async def extract_po(
    client: LLMClient,
    document: DocumentInput,
    settings: ExtractionSettings,
    *,
    salt: bytes | None = None,
) -> ExtractionResult:
    """`salt` keys `document_id`; None (production): a fresh random one for this call."""
    prompt = load_prompt(PROMPT_NAME, PROMPT_VERSION)
    request = StructuredRequest(
        system=prompt.system,
        content=build_content(prompt, document, salt=new_document_salt() if salt is None else salt),
        output_model=PurchaseOrderExtraction,
        prompt_version=prompt.prompt_version,
        schema_version=SCHEMA_VERSION,
        model=settings.model,
        max_output_tokens=settings.max_output_tokens,
        effort=settings.effort,
    )
    outcome = await call_with_retry(client, prompt, request, "extract")
    calls: tuple[RecordedCall[Any], ...] = outcome.calls
    if outcome.failure is not None or outcome.parsed is None:
        return ExtractionResult(
            status="failed",
            extraction=None,
            error_code=outcome.failure or "schema_validation_failed",
            warnings=(),
            calls=calls,
            prompt_version=prompt.prompt_version,
            prompt_sha256=prompt.sha256,
            grounding_checked=False,
        )
    extraction = outcome.parsed
    # Flag-only, each check crash-safe: the paid calls are never lost (`sec` M1).
    warnings, grounding_checked = run_checks(
        extraction, document.text if document.has_text else None, PO_MARKERS
    )
    return ExtractionResult(
        status="extracted",
        extraction=extraction,
        error_code=None,
        warnings=warnings,
        calls=calls,
        prompt_version=prompt.prompt_version,
        prompt_sha256=prompt.sha256,
        grounding_checked=grounding_checked,
    )
