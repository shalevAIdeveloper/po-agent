"""The streaming upload reader (M1 PR 13 T4, plan D3): caps, filename rules, detection."""

import asyncio
import hashlib
import threading
from collections.abc import AsyncIterator, Iterable
from uuid import UUID

import pytest

from app import uploads
from app.extraction.inputs.limits import MAX_FILE_BYTES
from app.uploads import (
    MAX_BODY_BYTES,
    MAX_PART_HEADERS,
    UPLOAD_CONCURRENCY,
    UPLOAD_CONCURRENCY_PER_USER,
    UPLOAD_GRACE_SECONDS,
    UPLOAD_IDLE_SECONDS,
    UPLOAD_MIN_BYTES_PER_SECOND,
    UPLOAD_READ_TIMEOUT_SECONDS,
    ReceivedUpload,
    UploadError,
    UploadSlots,
    clean_filename,
    read_upload,
)

BOUNDARY = "testboundary7MA4YWxkTrZu0gW"
CONTENT_TYPE = f"multipart/form-data; boundary={BOUNDARY}"
PDF = b"%PDF-1.7\n" + b"0" * 200


def part(
    data: bytes,
    *,
    name: str = "file",
    disposition: bytes | None = None,
    filename: bytes | None = b"po.pdf",
) -> bytes:
    if disposition is None:
        disposition = b'form-data; name="' + name.encode() + b'"'
        if filename is not None:
            disposition += b'; filename="' + filename + b'"'
    return (
        b"--" + BOUNDARY.encode() + b"\r\n"
        b"Content-Disposition: " + disposition + b"\r\n"
        b"Content-Type: application/octet-stream\r\n\r\n" + data + b"\r\n"
    )


def body(*parts: bytes) -> bytes:
    return b"".join(parts) + b"--" + BOUNDARY.encode() + b"--\r\n"


class Stream:
    """An async body that counts the chunks the reader actually pulled."""

    def __init__(self, chunks: Iterable[bytes]) -> None:
        self._chunks = iter(chunks)
        self.consumed = 0

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.consumed += 1
            yield chunk


def chunked(data: bytes, size: int = 64 * 1024) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)]


async def read(
    raw: bytes, *, content_type: str | None = CONTENT_TYPE, length: bool = True
) -> ReceivedUpload:
    return await read_upload(
        content_type=content_type,
        content_length=str(len(raw)) if length else None,
        chunks=Stream(chunked(raw)),
    )


async def expect_error(
    raw: bytes,
    status: int,
    code: str,
    *,
    content_type: str | None = CONTENT_TYPE,
    length: bool = True,
) -> UploadError:
    with pytest.raises(UploadError) as caught:
        await read(raw, content_type=content_type, length=length)
    assert (caught.value.status, caught.value.code) == (status, code)
    return caught.value


# --- happy path ---------------------------------------------------------------------------


async def test_hash_and_size_computed_while_streaming() -> None:
    upload = await read(body(part(PDF)))
    assert upload.size == len(PDF)
    assert upload.sha256 == hashlib.sha256(PDF).hexdigest()
    assert upload.data == PDF
    assert (upload.kind, upload.mime) == ("pdf", "application/pdf")
    assert upload.filename == "po.pdf"


async def test_declared_content_type_never_decides() -> None:
    # The part says octet-stream and the name says .png: the bytes say PDF.
    upload = await read(body(part(PDF, filename=b"photo.png")))
    assert upload.mime == "application/pdf"


async def test_repr_holds_no_filename_or_bytes() -> None:
    upload = await read(body(part(PDF, filename=b"canary-name-4711.pdf")))
    assert "canary-name-4711" not in repr(upload)
    assert "PDF-1.7" not in repr(upload)


# --- size ---------------------------------------------------------------------------------


async def test_declared_length_over_cap_is_413_before_reading() -> None:
    stream = Stream([body(part(PDF))])
    with pytest.raises(UploadError) as caught:
        await read_upload(
            content_type=CONTENT_TYPE, content_length=str(MAX_BODY_BYTES + 1), chunks=stream
        )
    assert (caught.value.status, caught.value.code) == (413, "file_too_large")
    assert stream.consumed == 0


async def test_chunked_body_over_cap_stops_at_the_cap() -> None:
    chunk = 1024 * 1024
    head = part(b"", filename=b"big.pdf").removesuffix(b"\r\n")
    # 30 MiB of file data offered; the reader must stop right after passing 20 MiB.
    chunks = [head, *([PDF[:9] + b"0" * (chunk - 9)] + [b"0" * chunk] * 29)]
    stream = Stream(chunks)
    with pytest.raises(UploadError) as caught:
        await read_upload(content_type=CONTENT_TYPE, content_length=None, chunks=stream)
    assert (caught.value.status, caught.value.code) == (413, "file_too_large")
    # head + 20 full MiB, then one more chunk passes the cap: nothing after it is read.
    assert stream.consumed == 1 + MAX_FILE_BYTES // chunk + 1


async def test_exact_cap_passes() -> None:
    data = PDF + b"0" * (MAX_FILE_BYTES - len(PDF))
    upload = await read(body(part(data)), length=False)
    assert upload.size == MAX_FILE_BYTES


async def test_cap_plus_one_is_413() -> None:
    data = PDF + b"0" * (MAX_FILE_BYTES + 1 - len(PDF))
    await expect_error(body(part(data)), 413, "file_too_large", length=False)


async def test_total_body_is_capped_even_without_file_bytes() -> None:
    # Bytes the parser never hands to the file (an epilogue after the closing boundary)
    # still count against the body cap.
    epilogue = b"x" * (MAX_BODY_BYTES + 10)
    await expect_error(body(part(PDF)) + epilogue, 413, "file_too_large", length=False)


async def test_non_file_part_is_refused_at_its_headers() -> None:
    junk = part(b"x" * (2 * 1024 * 1024), name="other", filename=None)
    stream = Stream(chunked(body(junk)))
    with pytest.raises(UploadError) as caught:
        await read_upload(content_type=CONTENT_TYPE, content_length=None, chunks=stream)
    assert (caught.value.status, caught.value.code) == (422, "invalid_request")
    assert stream.consumed == 1  # refused in the first chunk, the rest never read


def test_body_cap_is_the_file_cap_plus_16_kib() -> None:
    # Pinned as a number: a test that only reads the constant moves with it.
    assert MAX_BODY_BYTES == 20 * 1024 * 1024 + 16 * 1024


async def test_declared_length_at_the_body_cap_is_read() -> None:
    upload = await read_upload(
        content_type=CONTENT_TYPE,
        content_length=str(MAX_BODY_BYTES),
        chunks=Stream([body(part(PDF))]),
    )
    assert upload.size == len(PDF)


async def test_body_of_exactly_the_body_cap_passes() -> None:
    # The epilogue after the closing boundary is ignored by the parser but counted.
    raw = body(part(PDF))
    raw += b"x" * (MAX_BODY_BYTES - len(raw))
    assert len(raw) == MAX_BODY_BYTES
    upload = await read(raw, length=False)
    assert upload.size == len(PDF)


async def test_file_cap_stops_reading_before_the_body_cap() -> None:
    # The file passes MAX_FILE_BYTES well inside the body cap: reading stops at that
    # chunk, not when the body cap or the end of the stream is reached.
    chunk = 1024
    head = part(b"", filename=b"big.pdf").removesuffix(b"\r\n")
    first = PDF[:9] + b"0" * (chunk - 9)
    stream = Stream([head, first, *([b"0" * chunk] * (MAX_FILE_BYTES // chunk + 8))])
    with pytest.raises(UploadError) as caught:
        await read_upload(content_type=CONTENT_TYPE, content_length=None, chunks=stream)
    assert (caught.value.status, caught.value.code) == (413, "file_too_large")
    assert stream.consumed == 1 + MAX_FILE_BYTES // chunk + 1


async def test_header_flood_is_bounded() -> None:
    flood = (
        b"--"
        + BOUNDARY.encode()
        + b"\r\n"
        + b"".join(b"X-Pad-%d: %s\r\n" % (i, b"a" * 100) for i in range(2000))
        + b'Content-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\n'
        + PDF
        + b"\r\n"
    )
    await expect_error(body(flood), 422, "invalid_request")


async def test_one_long_part_header_line_is_refused() -> None:
    # Two lines (under the count cap), one of them over MAX_PART_HEADER_BYTES (8 KiB).
    long_line = (
        b"--"
        + BOUNDARY.encode()
        + b"\r\n"
        + b"X-Pad: "
        + b"a" * (9 * 1024)
        + b"\r\n"
        + b'Content-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\n'
        + PDF
        + b"\r\n"
    )
    await expect_error(body(long_line), 422, "invalid_request")


async def test_empty_file_is_422() -> None:
    await expect_error(body(part(b"")), 422, "empty_file")


# --- request shape ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type",
    [None, "application/pdf", "multipart/form-data", "multipart/mixed; boundary=x"],
)
async def test_not_multipart_with_boundary_is_415(content_type: str | None) -> None:
    await expect_error(body(part(PDF)), 415, "unsupported_media_type", content_type=content_type)


async def test_bad_content_length_is_422() -> None:
    with pytest.raises(UploadError) as caught:
        await read_upload(content_type=CONTENT_TYPE, content_length="12abc", chunks=Stream([]))
    assert (caught.value.status, caught.value.code) == (422, "invalid_request")


async def test_one_file_part_only() -> None:
    await expect_error(body(part(PDF), part(PDF)), 422, "invalid_request")


async def test_unknown_field_is_422() -> None:
    await expect_error(
        body(part(b"x", name="note", filename=None), part(PDF)), 422, "invalid_request"
    )


async def test_file_under_another_field_name_is_422() -> None:
    await expect_error(body(part(PDF, name="attachment")), 422, "invalid_request")


async def test_disposition_other_than_form_data_is_422() -> None:
    disposition = b'attachment; name="file"; filename="po.pdf"'
    await expect_error(body(part(PDF, disposition=disposition)), 422, "invalid_request")


async def test_two_content_disposition_headers_are_422() -> None:
    twice = (
        b"--" + BOUNDARY.encode() + b"\r\n"
        b'Content-Disposition: form-data; name="file"; filename="a.pdf"\r\n'
        b'Content-Disposition: form-data; name="file"; filename="b.pdf"\r\n\r\n' + PDF + b"\r\n"
    )
    await expect_error(body(twice), 422, "invalid_request")


async def test_missing_file_part_is_422() -> None:
    await expect_error(body(), 422, "invalid_request")


async def test_truncated_body_is_422() -> None:
    await expect_error(part(PDF), 422, "invalid_request")


async def test_missing_filename_is_422() -> None:
    await expect_error(body(part(PDF, filename=None)), 422, "invalid_request")


async def test_filename_star_alone_is_no_filename() -> None:
    disposition = b"form-data; name=\"file\"; filename*=UTF-8''po%20order.pdf"
    await expect_error(body(part(PDF, disposition=disposition)), 422, "invalid_request")


async def test_filename_star_is_ignored_next_to_filename() -> None:
    disposition = b'form-data; name="file"; filename="plain.pdf"; filename*=UTF-8\'\'other.pdf'
    upload = await read(body(part(PDF, disposition=disposition)))
    assert upload.filename == "plain.pdf"


# --- filename -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"po.pdf", "po.pdf"),
        (b"dir/sub/po.pdf", "po.pdf"),
        (b"dir\\sub\\po.pdf", "po.pdf"),
        ("Bestellung-Ü.pdf".encode(), "Bestellung-Ü.pdf"),
        # NFD "e" + combining acute becomes NFC "é".
        (("cafe" + chr(0x0301) + ".pdf").encode(), "caf" + chr(0xE9) + ".pdf"),
    ],
)
def test_filename_basename_and_nfc(raw: bytes, expected: str) -> None:
    assert clean_filename(raw) == expected


def test_filename_of_255_characters_passes_and_256_fails() -> None:
    assert clean_filename(("א" * 255).encode()) == "א" * 255
    with pytest.raises(UploadError) as caught:
        clean_filename(("א" * 256).encode())
    assert caught.value.code == "invalid_filename"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"dir/",
        b"\xff\xfe.pdf",  # not UTF-8
        "po\u0000.pdf".encode(),
        b"po\n.pdf",
        "po\u007f.pdf".encode(),
        "po\u0085.pdf".encode(),  # C1 control
    ],
)
def test_filename_control_chars_refused(raw: bytes) -> None:
    with pytest.raises(UploadError) as caught:
        clean_filename(raw)
    assert (caught.value.status, caught.value.code) == (422, "invalid_filename")


@pytest.mark.parametrize(
    "char", [*map(chr, range(0x202A, 0x202F)), *map(chr, range(0x2066, 0x206A))]
)
def test_filename_bidi_controls_refused(char: str) -> None:
    with pytest.raises(UploadError) as caught:
        clean_filename(f"invoice{char}fdp.exe".encode())
    assert caught.value.code == "invalid_filename"


async def test_bad_filename_in_request_is_422() -> None:
    name = ("a" + chr(0x202E) + "b.pdf").encode()
    await expect_error(body(part(PDF, filename=name)), 422, "invalid_filename")


# --- detection ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "code"),
    [
        (b"GIF89a" + b"\x00" * 100, "unsupported_type"),
        # A CFB container with no workbook streams: not a type we take.
        (bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 600, "unsupported_type"),
    ],
)
async def test_wrong_magic_bytes_is_415(data: bytes, code: str) -> None:
    await expect_error(body(part(data, filename=b"po.pdf")), 415, code)


# --- concurrency --------------------------------------------------------------------------

USERS = [UUID(int=n) for n in range(1, 10)]


async def test_concurrency_limit_is_503_busy_before_reading() -> None:
    slots = UploadSlots(UPLOAD_CONCURRENCY, per_user=UPLOAD_CONCURRENCY)
    held = [slots.hold(USERS[n]) for n in range(UPLOAD_CONCURRENCY)]
    for slot in held:
        await slot.__aenter__()
    with pytest.raises(UploadError) as caught:
        async with slots.hold(USERS[8]):
            pytest.fail("a fifth upload must not start")
    assert (caught.value.status, caught.value.code) == (503, "busy")
    assert caught.value.retry_after is not None and caught.value.retry_after > 0
    await held[0].__aexit__(None, None, None)
    async with slots.hold(USERS[8]):
        pass  # a released slot is usable again
    for slot in held[1:]:
        await slot.__aexit__(None, None, None)


async def test_one_user_cannot_take_every_slot() -> None:
    # sec T11 M-1: a trickling client holds at most UPLOAD_CONCURRENCY_PER_USER slots.
    slots = UploadSlots()
    assert UPLOAD_CONCURRENCY_PER_USER == 2 < UPLOAD_CONCURRENCY
    held = [slots.hold(USERS[0]) for _ in range(UPLOAD_CONCURRENCY_PER_USER)]
    for slot in held:
        await slot.__aenter__()
    with pytest.raises(UploadError) as caught:
        async with slots.hold(USERS[0]):
            pytest.fail("a third upload of the same user must not start")
    assert caught.value.code == "busy"
    async with slots.hold(USERS[1]):
        pass  # another user still gets a slot
    for slot in held:
        await slot.__aexit__(None, None, None)
    async with slots.hold(USERS[0]):
        pass  # released per user too


async def test_slot_is_released_on_error() -> None:
    slots = UploadSlots(1)
    with pytest.raises(RuntimeError):
        async with slots.hold(USERS[0]):
            raise RuntimeError
    async with slots.hold(USERS[0]):
        pass


# --- sec T11 fixes ------------------------------------------------------------------------


class StalledStream:
    """Sends the part headers, then nothing: a client trickling or stuck."""

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield part(b"", filename=b"po.pdf").removesuffix(b"\r\n")
        await asyncio.sleep(3600)
        yield b""


async def test_stalled_body_is_408_within_the_deadline() -> None:
    assert UPLOAD_READ_TIMEOUT_SECONDS == 120.0
    with pytest.raises(UploadError) as caught:
        await read_upload(
            content_type=CONTENT_TYPE,
            content_length=None,
            chunks=StalledStream(),
            read_timeout_seconds=0.05,
        )
    assert (caught.value.status, caught.value.code) == (408, "upload_timeout")


@pytest.mark.parametrize("length", [chr(0x661) + chr(0x662), chr(0xFF11), "+12", "-1", " 12"])
async def test_non_ascii_or_signed_content_length_is_422(length: str) -> None:
    with pytest.raises(UploadError) as caught:
        await read_upload(content_type=CONTENT_TYPE, content_length=length, chunks=Stream([]))
    assert (caught.value.status, caught.value.code) == (422, "invalid_request")


@pytest.mark.parametrize(
    "char", [chr(c) for c in (0x200E, 0x200F, 0x061C, 0x200B, 0x200D, 0xFEFF, 0x2028, 0x2029)]
)
def test_filename_format_and_separator_chars_refused(char: str) -> None:
    with pytest.raises(UploadError) as caught:
        clean_filename(f"po{char}.pdf".encode())
    assert caught.value.code == "invalid_filename"


async def test_detection_runs_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bool] = []

    def detect(data: bytes) -> str:
        seen.append(threading.current_thread() is threading.main_thread())
        return "pdf"

    monkeypatch.setattr(uploads, "detect_kind", detect)
    await read(body(part(PDF)))
    assert seen == [False]


@pytest.mark.parametrize("length", [chr(0x661) + chr(0x662), chr(0xFF11) + chr(0xFF12)])
async def test_non_ascii_content_length_is_422_even_with_a_valid_body(length: str) -> None:
    # Unicode digits pass str.isdigit() and int() reads them; only the ASCII check refuses.
    with pytest.raises(UploadError) as caught:
        await read_upload(
            content_type=CONTENT_TYPE, content_length=length, chunks=Stream([body(part(PDF))])
        )
    assert (caught.value.status, caught.value.code) == (422, "invalid_request")


def _part_with_pads(pads: int) -> bytes:
    return (
        b"--"
        + BOUNDARY.encode()
        + b"\r\n"
        + b"".join(b"X-Pad-%d: a\r\n" % i for i in range(pads))
        + b'Content-Disposition: form-data; name="file"; filename="a.pdf"\r\n\r\n'
        + PDF
        + b"\r\n"
    )


async def test_part_header_count_at_the_cap_is_read() -> None:
    assert MAX_PART_HEADERS == 8
    upload = await read(body(_part_with_pads(MAX_PART_HEADERS - 1)))
    assert upload.size == len(PDF)


async def test_one_part_header_over_the_count_cap_is_422() -> None:
    await expect_error(body(_part_with_pads(MAX_PART_HEADERS)), 422, "invalid_request")


# --- sec fix pass: throughput floor and cancellation --------------------------------------


class Trickle:
    """Sends the part headers, then one byte per `gap` seconds of a fake clock."""

    def __init__(self, clock: list[float], gap: float, real_sleep: float = 0.0) -> None:
        self.clock, self.gap, self.real_sleep = clock, gap, real_sleep

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield part(b"", filename=b"po.pdf").removesuffix(b"\r\n")
        yield PDF[:9]
        for _ in range(100):  # bounded: without the floor the read ends 422, not a hang
            self.clock[0] += self.gap
            if self.real_sleep:
                await asyncio.sleep(self.real_sleep)
            yield b"0"


async def test_slow_body_is_408_after_the_grace_period() -> None:
    # One byte every 2 s: within the idle limit, far under the throughput floor.
    assert (UPLOAD_GRACE_SECONDS, UPLOAD_MIN_BYTES_PER_SECOND) == (10.0, 16 * 1024)
    clock = [0.0]
    with pytest.raises(UploadError) as caught:
        await read_upload(
            content_type=CONTENT_TYPE,
            content_length=None,
            chunks=Trickle(clock, gap=2.0),
            clock=lambda: clock[0],
        )
    assert (caught.value.status, caught.value.code) == (408, "upload_timeout")
    assert UPLOAD_GRACE_SECONDS < clock[0] <= UPLOAD_GRACE_SECONDS + 2.0


async def test_fast_body_passes_the_floor() -> None:
    clock = [0.0]
    raw = body(part(PDF + b"0" * 300_000))
    chunks = [raw[i : i + 65536] for i in range(0, len(raw), 65536)]

    async def timed() -> AsyncIterator[bytes]:
        for chunk in chunks:
            clock[0] += 1.0  # 64 KiB/s, over the floor
            yield chunk

    upload = await read_upload(
        content_type=CONTENT_TYPE, content_length=None, chunks=timed(), clock=lambda: clock[0]
    )
    assert upload.size == len(PDF) + 300_000


async def test_idle_gap_is_408() -> None:
    assert UPLOAD_IDLE_SECONDS == 10.0
    with pytest.raises(UploadError) as caught:
        await read_upload(
            content_type=CONTENT_TYPE,
            content_length=None,
            chunks=StalledStream(),
            idle_timeout_seconds=0.05,
        )
    assert (caught.value.status, caught.value.code) == (408, "upload_timeout")


async def test_cancelled_upload_releases_both_counters() -> None:
    slots = UploadSlots()
    entered = asyncio.Event()

    async def held() -> None:
        async with slots.hold(USERS[0]):
            entered.set()
            await asyncio.sleep(3600)

    task = asyncio.create_task(held())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with slots.hold(USERS[0]), slots.hold(USERS[0]):
        pass  # both of the user's slots are free again
