"""The worker's storage client over a mock transport (PR 14 plan D2; criterion 3).

The real storage-api runs in tests/integration/test_extract_integration.py.
"""

import hashlib
import io
import json
from collections.abc import AsyncIterator, Callable
from uuid import UUID

import httpx
import pytest
from pydantic import SecretStr

from app.extraction.inputs.limits import MAX_FILE_BYTES
from app.logging import configure_logging
from app.worker.errors import JobError
from app.worker.storage import (
    PARSE_RECORD_MAX_BYTES,
    WorkerStorage,
    parse_path,
    source_path,
)

ORG = UUID("11111111-1111-4111-8111-111111111111")
DOC = UUID("22222222-2222-4222-8222-222222222222")
KEY = "sb_" + "secret_" + "worker-storage-canary"
BODY_CANARY = "ACME-BODY-CANARY-123 Main St"
DATA = b"%PDF-1.7 canary bytes"
SHA = hashlib.sha256(DATA).hexdigest()
SOURCE = f"{ORG}/{DOC}/original"

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler, seen: list[httpx.Request] | None = None) -> WorkerStorage:
    def wrapped(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return handler(request)

    return WorkerStorage.create(
        "http://storage.test", SecretStr(KEY), transport=httpx.MockTransport(wrapped)
    )


def _storage_error(status: int | str, error: str = "x") -> httpx.Response:
    # storage-api: HTTP 400 with the real status in the body, as a string (P1).
    return httpx.Response(
        400, json={"statusCode": str(status), "error": error, "message": BODY_CANARY}
    )


async def _download(storage: WorkerStorage, *, path: str = SOURCE, sha: str = SHA) -> bytes:
    return await storage.download_original(
        org_id=ORG, document_id=DOC, storage_path=path, sha256=sha
    )


# ===== requests =====
async def test_requests_carry_the_secret_key_and_only_paths_from_ids() -> None:
    seen: list[httpx.Request] = []
    storage = _client(lambda _r: httpx.Response(200, content=DATA), seen)

    assert await _download(storage) == DATA
    await storage.get_parse_record(org_id=ORG, document_id=DOC)
    await storage.put_parse_record(org_id=ORG, document_id=DOC, data=b"{}")

    assert [(r.method, r.url.path) for r in seen] == [
        ("GET", f"/storage/v1/object/authenticated/documents/{ORG}/{DOC}/original"),
        ("GET", f"/storage/v1/object/authenticated/parses/{ORG}/{DOC}/parse.v1.json"),
        ("POST", f"/storage/v1/object/parses/{ORG}/{DOC}/parse.v1.json"),
    ]
    for request in seen:
        assert request.headers["apikey"] == KEY
        assert request.headers["authorization"] == f"Bearer {KEY}"
    put = seen[-1]
    assert (put.headers["x-upsert"], put.headers["content-type"]) == ("true", "application/json")
    assert (source_path(ORG, DOC), parse_path(ORG, DOC)) == (
        f"{ORG}/{DOC}/original",
        f"{ORG}/{DOC}/parse.v1.json",
    )


def test_the_client_ignores_the_environment_and_never_follows_redirects() -> None:
    storage = WorkerStorage.create("http://storage.test", SecretStr(KEY))
    assert storage.http.follow_redirects is False
    assert storage.http._trust_env is False
    assert KEY not in repr(storage)


async def test_a_storage_path_other_than_the_ids_is_internal_error_before_any_request() -> None:
    seen: list[httpx.Request] = []
    storage = _client(lambda _r: httpx.Response(200, content=DATA), seen)

    for path in (f"{ORG}/{DOC}/original2", f"{DOC}/{ORG}/original", f"{ORG}/{DOC}/../x"):
        with pytest.raises(JobError) as error:
            await _download(storage, path=path)
        assert error.value.code == "internal_error"
    assert seen == []


# ===== the download: SHA-256 and the cap (sec M2) =====
async def test_another_sha256_is_source_mismatch() -> None:
    storage = _client(lambda _r: httpx.Response(200, content=DATA + b"x"))
    with pytest.raises(JobError) as error:
        await _download(storage)
    assert error.value.code == "source_mismatch"


async def test_the_download_stops_after_the_cap_plus_one() -> None:
    sent: list[int] = []

    def endless(_request: httpx.Request) -> httpx.Response:
        async def chunks() -> AsyncIterator[bytes]:
            while True:
                sent.append(1)
                yield b"x" * (1024 * 1024)

        return httpx.Response(200, content=chunks())

    with pytest.raises(JobError) as error:
        await _download(_client(endless), sha=hashlib.sha256(b"").hexdigest())
    assert error.value.code == "source_mismatch"
    assert len(sent) <= MAX_FILE_BYTES // (1024 * 1024) + 2


async def test_a_body_over_the_cap_is_source_mismatch_even_if_its_capped_read_matches() -> None:
    # The length check stands on its own: the hash of the first MAX_FILE_BYTES + 1 bytes
    # (all that is read) matching the document's sha256 must not let a longer body through.
    body = b"b" * (MAX_FILE_BYTES + 16)
    capped_sha = hashlib.sha256(body[: MAX_FILE_BYTES + 1]).hexdigest()
    storage = _client(lambda _r: httpx.Response(200, content=body))

    with pytest.raises(JobError) as error:
        await _download(storage, sha=capped_sha)
    assert error.value.code == "source_mismatch"


async def test_a_body_at_the_cap_with_its_hash_is_accepted() -> None:
    data = b"a" * MAX_FILE_BYTES
    storage = _client(lambda _r: httpx.Response(200, content=data))
    assert await _download(storage, sha=hashlib.sha256(data).hexdigest()) == data


# ===== error mapping (D2's table, statusCode as a string) =====
@pytest.mark.parametrize(
    ("status", "download", "get_parse", "put_parse"),
    [
        (404, "source_missing", None, "internal_error"),
        (401, "storage_auth", "storage_auth", "storage_auth"),
        (403, "storage_auth", "storage_auth", "storage_auth"),
        (400, "source_missing", "internal_error", "internal_error"),
        (409, "source_missing", "internal_error", "internal_error"),
        (413, "source_missing", "internal_error", "internal_error"),
        (415, "source_missing", "internal_error", "internal_error"),
        (429, "storage_unavailable", "storage_unavailable", "storage_unavailable"),
        (500, "storage_unavailable", "storage_unavailable", "storage_unavailable"),
        (503, "storage_unavailable", "storage_unavailable", "storage_unavailable"),
    ],
)
@pytest.mark.parametrize("shape", ["body-400", "plain"])
async def test_every_status_maps_as_d2_says(
    status: int, download: str, get_parse: str | None, put_parse: str, shape: str
) -> None:
    def respond(_request: httpx.Request) -> httpx.Response:
        if shape == "body-400":
            return _storage_error(status)
        return httpx.Response(status, text=BODY_CANARY)

    storage = _client(respond)

    with pytest.raises(JobError) as error:
        await _download(storage)
    assert error.value.code == download
    if get_parse is None:
        assert await storage.get_parse_record(org_id=ORG, document_id=DOC) is None
    else:
        with pytest.raises(JobError) as error:
            await storage.get_parse_record(org_id=ORG, document_id=DOC)
        assert error.value.code == get_parse
    with pytest.raises(JobError) as error:
        await storage.put_parse_record(org_id=ORG, document_id=DOC, data=b"{}")
    assert error.value.code == put_parse


@pytest.mark.parametrize("status", [301, 302, 204])
async def test_any_other_status_is_internal_error(status: int) -> None:
    storage = _client(lambda _r: httpx.Response(status, headers={"location": "http://evil.test/"}))
    with pytest.raises(JobError) as error:
        await _download(storage)
    assert error.value.code == "internal_error"


@pytest.mark.parametrize(
    "raised", [httpx.ConnectError("x"), httpx.ReadTimeout("x"), httpx.RemoteProtocolError("x")]
)
async def test_transport_errors_are_storage_unavailable(raised: Exception) -> None:
    def fail(_request: httpx.Request) -> httpx.Response:
        raise raised

    storage = _client(fail)
    for call in (
        lambda: _download(storage),
        lambda: storage.get_parse_record(org_id=ORG, document_id=DOC),
        lambda: storage.put_parse_record(org_id=ORG, document_id=DOC, data=b"{}"),
    ):
        with pytest.raises(JobError) as error:
            await call()
        assert error.value.code == "storage_unavailable"
        assert error.value.__cause__ is None and error.value.__suppress_context__


async def test_an_oversized_stored_record_reads_as_absent() -> None:
    storage = _client(lambda _r: httpx.Response(200, content=b"x" * (PARSE_RECORD_MAX_BYTES + 1)))
    assert await storage.get_parse_record(org_id=ORG, document_id=DOC) is None


# ===== logs: never the body, the key, the bytes or the path's ids beyond the document =====
async def test_logs_carry_the_operation_and_status_only() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    storage = _client(lambda _r: _storage_error(404, "not_found"))

    with pytest.raises(JobError):
        await _download(storage)
    with pytest.raises(JobError):
        await storage.put_parse_record(org_id=ORG, document_id=DOC, data=DATA)

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [(line["event"], line["op"], line["status"]) for line in lines] == [
        ("worker.storage_error", "download", 404),
        ("worker.storage_error", "put_parse", 404),
    ]
    for canary in (BODY_CANARY, KEY, DATA.decode(), SHA, "not_found"):
        assert canary not in stream.getvalue()
