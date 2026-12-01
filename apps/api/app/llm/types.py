"""Provider-neutral request/result types for structured LLM calls (ADR 0011)."""

import hashlib
import json
import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Final, Literal

from pydantic import BaseModel

Effort = Literal["low", "medium", "high", "xhigh", "max"]
ImageMediaType = Literal["image/png", "image/jpeg", "image/gif", "image/webp"]
# ok: parsed is set. The others are billed calls without a usable result: they are
# results (with usage and cost), not exceptions, so every paid call can be recorded.
Outcome = Literal["ok", "invalid_output", "refusal", "truncated"]

# 2 (M1 PR 9b): an image is keyed by its decoded content (`ImagePart.content_key`), not
# the SHA-256 of its encoded bytes, which differ by platform for the same pixels.
FINGERPRINT_VERSION: Final = 2
_SHA256_HEX: Final = re.compile(r"[0-9a-f]{64}")
_MODE: Final = re.compile(r"[A-Za-z0-9;]{1,16}")  # a Pillow mode name, e.g. RGB, L, I;16


@dataclass(frozen=True, slots=True)
class TextPart:
    text: str


@dataclass(frozen=True, slots=True)
class ImagePart:
    """Image bytes sent as they are, plus what identifies them: the decoded content.

    `mode`, `width`, `height` and `pixels_sha256` (SHA-256 of the decoded pixel bytes) are
    computed once where the image is encoded (`app.extraction.inputs.image.image_part`, in
    the parse child) and carried with it. PNG/JPEG encoders differ by platform (zlib
    version), so the same page gives other bytes on Windows and Linux but the same pixels.

    The identity must come from `image_part` (or, in the parent, from the checked wire
    reply in `wire.py`): never build one elsewhere in `app/`, an identity that matches
    nothing would key replay and `document_id` wrongly. Enforced by
    `tests/test_image_part_construction.py`.
    """

    data: bytes = field(repr=False)
    media_type: ImageMediaType
    mode: str
    width: int
    height: int
    pixels_sha256: str

    def __post_init__(self) -> None:
        # Messages name the field, never a value (the part holds document content).
        if not (isinstance(self.mode, str) and _MODE.fullmatch(self.mode)):
            raise ValueError("image part: bad mode")
        for size in (self.width, self.height):
            if type(size) is not int or size <= 0:
                raise ValueError("image part: bad size")
        if not (isinstance(self.pixels_sha256, str) and _SHA256_HEX.fullmatch(self.pixels_sha256)):
            raise ValueError("image part: bad pixels_sha256")

    def content_key(self) -> dict[str, str | int]:
        """What identifies the image in a fingerprint and a document id (one place)."""
        return {
            "media_type": self.media_type,
            "mode": self.mode,
            "width": self.width,
            "height": self.height,
            "pixels_sha256": self.pixels_sha256,
        }


ContentPart = TextPart | ImagePart


@dataclass(frozen=True, slots=True)
class StructuredRequest[T: BaseModel]:
    """One schema-constrained call. Document content goes only into `content` (user turn)."""

    system: str = field(repr=False)
    content: tuple[ContentPart, ...] = field(repr=False)
    output_model: type[T]
    prompt_version: str  # "<name>/v<N>"
    schema_version: str  # e.g. "po_extraction.v1"
    model: str
    max_output_tokens: int
    # None: not sent, the model's default (for a model that may not support effort).
    effort: Effort | None = "medium"

    def fingerprint(self) -> str:
        """Stable key of everything that decides the output (replay cassettes, PR 7)."""
        parts: list[dict[str, str | int]] = []
        for part in self.content:
            if isinstance(part, TextPart):
                parts.append({"type": "text", "text": part.text})
            else:
                parts.append({"type": "image", **part.content_key()})
        # The schema itself, not only its version label: an edit without a version bump
        # must not replay old answers (`sec` L5).
        schema = json.dumps(
            self.output_model.model_json_schema(mode="validation"),
            sort_keys=True,
            separators=(",", ":"),
        )
        payload = {
            "v": FINGERPRINT_VERSION,
            "prompt_version": self.prompt_version,
            "schema_version": self.schema_version,
            "schema_sha256": hashlib.sha256(schema.encode("utf-8")).hexdigest(),
            "model": self.model,
            "effort": self.effort,
            "max_output_tokens": self.max_output_tokens,
            "system": self.system,
            "content": parts,
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """A sanitized validation error: field path + message, never the offending input."""

    path: str
    type: str
    message: str


@dataclass(frozen=True, slots=True)
class LLMResult[T: BaseModel]:
    outcome: Outcome
    # Extracted document data: never in a repr or a log line (`sec` L7).
    parsed: T | None = field(repr=False)
    validation_errors: tuple[ValidationIssue, ...]
    # The model's JSON text as returned (document data: stored, never logged).
    raw_output: str | None = field(repr=False)
    provider: str
    model: str
    provider_request_id: str | None
    stop_reason: str | None
    latency_ms: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None
    # Transport retries the SDK made inside this call (each may have been billed: the
    # live eval budget charges them, M1-LIVE-RETRIES). 0 for fake and replay; never in a
    # cassette (Q-PR9-2).
    retries_taken: int = 0

    def __post_init__(self) -> None:
        # A negative count would lower the live budget's charge (`sec` L1, PR 9a).
        if self.retries_taken < 0:
            raise ValueError(f"retries_taken must be >= 0, got {self.retries_taken}")
