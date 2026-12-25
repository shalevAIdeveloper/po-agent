"""The upload request reader (M1 PR 13, plan D2/D3): multipart, streamed, capped.

The body is read from the ASGI stream as it arrives (never spooled by FastAPI): a declared
`Content-Length` over the cap is refused before any byte is read, and a chunked body is
refused the moment the file passes MAX_FILE_BYTES. The SHA-256 and the size are computed
while streaming. The type comes from the bytes only (`detect_kind`), never from the
filename or a declared Content-Type.

Untrusted input: the filename is display data (never logged, never used for the type), and
neither it nor the bytes appear in an error, a log line or a repr.
"""

import asyncio
import hashlib
import time
import unicodedata
from collections.abc import AsyncIterable, AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final
from uuid import UUID

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

from app.extraction.inputs.detect import DocumentKind, detect_kind
from app.extraction.inputs.errors import InputError
from app.extraction.inputs.limits import MAX_FILE_BYTES, UPLOAD_MIME_BY_KIND

if TYPE_CHECKING:  # the TypedDict exists only for type checkers in python-multipart
    from python_multipart.multipart import MultipartCallbacks

# Room for the multipart framing around the one file part (boundaries, part headers).
MULTIPART_OVERHEAD: Final = 16 * 1024
MAX_BODY_BYTES: Final = MAX_FILE_BYTES + MULTIPART_OVERHEAD
# One part header line, and header lines per part: a header flood is refused long before
# the body cap.
MAX_PART_HEADER_BYTES: Final = 8 * 1024
MAX_PART_HEADERS: Final = 8
# Uploads held in memory at once per API process (Q-PR13-8: up to 20 MB each + detection).
UPLOAD_CONCURRENCY: Final = 4
UPLOAD_CONCURRENCY_PER_USER: Final = 2
BUSY_RETRY_AFTER_SECONDS: Final = 2
# The whole request body: 20 MB at ~1.4 Mbit/s still fits; a trickle doesn't.
UPLOAD_READ_TIMEOUT_SECONDS: Final = 120.0
# A slow sender is refused early, so a few accounts can't keep every slot busy for the
# whole deadline (`sec` fix pass, M-1 residual): no gap between chunks over 10 s, and
# after a 10 s grace the average must stay at 16 KiB/s or more (20 MB needs ~170 KiB/s
# to meet the deadline anyway).
UPLOAD_IDLE_SECONDS: Final = 10.0
UPLOAD_GRACE_SECONDS: Final = 10.0
UPLOAD_MIN_BYTES_PER_SECOND: Final = 16 * 1024
MAX_FILENAME_CHARS: Final = 255
FILE_FIELD: Final = b"file"

# Refused in a filename: control characters (Cc, the DB rule, C1 included), format
# characters (Cf: bidi embeddings, overrides and isolates such as "invoice<U+202E>fdp.exe"
# shown as "invoiceexe.pdf", LRM/RLM, zero-width characters, U+FEFF), and line and
# paragraph separators (Zl, Zp) (Q-PR13-9, `sec` T11 L-6).
_REFUSED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Zl", "Zp"})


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
    character of a refused category (control, format, line or paragraph separator)."""
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise _invalid_filename() from None
    name = unicodedata.normalize("NFC", text.replace("\\", "/").rsplit("/", 1)[-1])
    if not 1 <= len(name) <= MAX_FILENAME_CHARS:
        raise _invalid_filename()
    if any(unicodedata.category(char) in _REFUSED_CATEGORIES for char in name):
        raise _invalid_filename()
    return name


class UploadSlots:
    """At most `limit` uploads in flight per process, and `per_user` per caller; one more
    is refused at once (503 `busy`), before its body is read, so one user can't take every
    slot (`sec` T11 M-1). One event loop per process, so plain counters are enough."""

    def __init__(
        self, limit: int = UPLOAD_CONCURRENCY, per_user: int = UPLOAD_CONCURRENCY_PER_USER
    ) -> None:
        self._limit = limit
        self._per_user = per_user
        self._in_use = 0
        self._by_user: dict[UUID, int] = {}

    @asynccontextmanager
    async def hold(self, user_id: UUID) -> AsyncIterator[None]:
        mine = self._by_user.get(user_id, 0)
        if self._in_use >= self._limit or mine >= self._per_user:
            raise UploadError(503, "busy", retry_after=BUSY_RETRY_AFTER_SECONDS)
        self._in_use += 1
        self._by_user[user_id] = mine + 1
        try:
            yield
        finally:
            self._in_use -= 1
            left = self._by_user[user_id] - 1
            if left:
                self._by_user[user_id] = left
            else:
                del self._by_user[user_id]


async def read_upload(
    *,
    content_type: str | None,
    content_length: str | None,
    chunks: AsyncIterable[bytes],
    read_timeout_seconds: float = UPLOAD_READ_TIMEOUT_SECONDS,
    idle_timeout_seconds: float = UPLOAD_IDLE_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> ReceivedUpload:
    """Reads one `multipart/form-data` body holding exactly one part named `file`.

    Raises UploadError: 408 `upload_timeout`, 413 `file_too_large`, 415
    `unsupported_media_type` or the detection code, 422 `invalid_request` /
    `invalid_filename` / `empty_file`.
    """
    boundary = _boundary(content_type)
    if content_length is not None:
        if not (content_length.isascii() and content_length.isdigit()):
            raise UploadError(422, "invalid_request")
        if int(content_length) > MAX_BODY_BYTES:
            raise UploadError(413, "file_too_large")

    collector = _Collector()
    parser = MultipartParser(
        boundary,
        collector.callbacks(),
        max_header_count=MAX_PART_HEADERS,
        max_header_size=MAX_PART_HEADER_BYTES,
    )
    total = 0
    started = clock()
    stream = aiter(chunks)
    try:
        # The whole body within one deadline, no long gap, and a minimum average rate after
        # the grace period: a client trickling bytes can't hold an upload slot for long
        # (`sec` T11 M-1).
        async with asyncio.timeout(read_timeout_seconds):
            while True:
                try:
                    chunk = await asyncio.wait_for(anext(stream), idle_timeout_seconds)
                except StopAsyncIteration:
                    break
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    raise UploadError(413, "file_too_large")
                elapsed = clock() - started
                if elapsed > UPLOAD_GRACE_SECONDS and total < UPLOAD_MIN_BYTES_PER_SECOND * elapsed:
                    raise TimeoutError
                parser.write(chunk)
        parser.finalize()
    except MultipartParseError:
        raise UploadError(422, "invalid_request") from None
    except TimeoutError:
        raise UploadError(408, "upload_timeout") from None
    return await collector.result()


def _boundary(content_type: str | None) -> bytes:
    if content_type is None:
        raise UploadError(415, "unsupported_media_type")
    ctype, options = parse_options_header(content_type)
    boundary = options.get(b"boundary", b"")
    if ctype != b"multipart/form-data" or not boundary:
        raise UploadError(415, "unsupported_media_type")
    return boundary


class _Collector:
    """Parser callbacks: the one file part's name, bytes, size and running hash."""

    def __init__(self) -> None:
        self._header_name = bytearray()
        self._header_value = bytearray()
        self._disposition: bytes | None = None
        self._in_file = False
        self._parts = 0
        self._ended = False
        self.filename: str | None = None
        self.data = bytearray()
        self.hasher = hashlib.sha256()

    def callbacks(self) -> "MultipartCallbacks":
        return {
            "on_part_begin": self._part_begin,
            "on_header_field": self._header_field,
            "on_header_value": self._header_value_data,
            "on_header_end": self._header_end,
            "on_headers_finished": self._headers_finished,
            "on_part_data": self._part_data,
            "on_end": self._end,
        }

    def _part_begin(self) -> None:
        self._parts += 1
        if self._parts > 1:
            raise UploadError(422, "invalid_request")  # a second part of any kind
        self._disposition = None

    def _header_field(self, data: bytes, start: int, end: int) -> None:
        self._header_name += data[start:end]

    def _header_value_data(self, data: bytes, start: int, end: int) -> None:
        self._header_value += data[start:end]

    def _header_end(self) -> None:
        if bytes(self._header_name).strip().lower() == b"content-disposition":
            if self._disposition is not None:
                raise UploadError(422, "invalid_request")
            self._disposition = bytes(self._header_value).strip()
        self._header_name.clear()
        self._header_value.clear()

    def _headers_finished(self) -> None:
        if self._disposition is None:
            raise UploadError(422, "invalid_request")
        kind, options = parse_options_header(self._disposition)
        if kind != b"form-data" or options.get(b"name") != FILE_FIELD:
            raise UploadError(422, "invalid_request")
        raw_name = options.get(b"filename")
        if raw_name is None:  # `filename*` alone is ignored by the parser (P4)
            raise UploadError(422, "invalid_request")
        self.filename = clean_filename(raw_name)
        self._in_file = True

    def _part_data(self, data: bytes, start: int, end: int) -> None:
        if not self._in_file:
            return
        piece = data[start:end]
        if len(self.data) + len(piece) > MAX_FILE_BYTES:
            raise UploadError(413, "file_too_large")
        self.data += piece
        self.hasher.update(piece)

    def _end(self) -> None:
        self._ended = True

    async def result(self) -> ReceivedUpload:
        if not self._ended or self.filename is None:
            raise UploadError(422, "invalid_request")  # truncated, or no file part
        if not self.data:
            raise UploadError(422, "empty_file")
        # One immutable copy; the buffer is released at once, so two copies of a file live
        # only for this instant (`sec` T11 L-7; R3).
        data = bytes(self.data)
        self.data = bytearray()
        try:
            # Detection opens ZIP directories and XML: off the event loop (`sec` T11 L-5).
            kind = await asyncio.to_thread(detect_kind, data)
        except InputError as error:
            raise UploadError(415, error.code) from None
        return ReceivedUpload(
            data=data,
            filename=self.filename,
            sha256=self.hasher.hexdigest(),
            size=len(data),
            kind=kind,
            mime=UPLOAD_MIME_BY_KIND[kind],
        )
