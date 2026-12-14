"""The upload request reader (M1 PR 13, plan D2/D3): multipart, streamed, capped.

The body is read from the ASGI stream as it arrives (never spooled by FastAPI): a declared
`Content-Length` over the cap is refused before any byte is read, and a chunked body is
refused the moment the file passes MAX_FILE_BYTES. The SHA-256 and the size are computed
while streaming. The type comes from the bytes only (`detect_kind`), never from the
filename or a declared Content-Type.

Untrusted input: the filename is display data (never logged, never used for the type), and
neither it nor the bytes appear in an error, a log line or a repr.
"""

import unicodedata
from collections.abc import AsyncIterable, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Final

from app.extraction.inputs.detect import DocumentKind
from app.extraction.inputs.limits import MAX_FILE_BYTES

# Room for the multipart framing around the one file part (boundaries, part headers).
MULTIPART_OVERHEAD: Final = 16 * 1024
MAX_BODY_BYTES: Final = MAX_FILE_BYTES + MULTIPART_OVERHEAD
# All header lines of one part together (a header flood is refused well before the cap).
MAX_PART_HEADER_BYTES: Final = 8 * 1024
# Uploads held in memory at once per API process (Q-PR13-8: up to 20 MB each + detection).
UPLOAD_CONCURRENCY: Final = 4
BUSY_RETRY_AFTER_SECONDS: Final = 2
MAX_FILENAME_CHARS: Final = 255
FILE_FIELD: Final = b"file"

# Bidi embedding, override and isolate controls: they can make "invoice‮fdp.exe" display
# as "invoiceexe.pdf" (Q-PR13-9).
_BIDI_CONTROLS: Final = frozenset(
    {*map(chr, range(0x202A, 0x202F)), *map(chr, range(0x2066, 0x206A))}
)


class UploadError(Exception):
    """A refused upload: an HTTP status and a stable code, never request data."""

    def __init__(self, status: int, code: str, *, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class ReceivedUpload:
    """One accepted file. The bytes and the filename are kept out of the repr."""

    data: bytes = field(repr=False)
    filename: str = field(repr=False)
    sha256: str
    size: int
    kind: DocumentKind
    mime: str


def _invalid_filename() -> UploadError:
    return UploadError(422, "invalid_filename")


def clean_filename(raw: bytes) -> str:
    """The display name: strict UTF-8, last path segment, NFC, 1-255 characters, no
    control characters (the DB rule, C1 included) and no bidi controls."""
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _invalid_filename() from None
    name = unicodedata.normalize("NFC", text.replace("\\", "/").rsplit("/", 1)[-1])
    if not 1 <= len(name) <= MAX_FILENAME_CHARS:
        raise _invalid_filename()
    if any(unicodedata.category(char) == "Cc" or char in _BIDI_CONTROLS for char in name):
        raise _invalid_filename()
    return name


class UploadSlots:
    """At most `limit` uploads in flight; one more is refused at once (503 `busy`), before
    its body is read. One event loop per process, so a plain counter is enough."""

    def __init__(self, limit: int = UPLOAD_CONCURRENCY) -> None:
        self._limit = limit
        self._in_use = 0

    @asynccontextmanager
    async def hold(self) -> AsyncIterator[None]:
        if self._in_use >= self._limit:
            raise UploadError(503, "busy", retry_after=BUSY_RETRY_AFTER_SECONDS)
        self._in_use += 1
        try:
            yield
        finally:
            self._in_use -= 1


async def read_upload(
    *,
    content_type: str | None,
    content_length: str | None,
    chunks: AsyncIterable[bytes],
) -> ReceivedUpload:
    raise NotImplementedError  # part B
