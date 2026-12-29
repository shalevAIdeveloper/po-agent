"""The storage client (M1 PR 13 T5, plan D4 as amended by the probe, P2)."""

import asyncio
import hashlib
import json
import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from uuid import UUID

import httpx
import pytest
import structlog

from app.extraction.inputs.limits import MAX_FILE_BYTES
from app.storage import (
    ERROR_BODY_LIMIT,
    STORAGE_BUCKET,
    ObjectExistsError,
    StorageClient,
    StorageError,
)

ORG = UUID("11111111-1111-4111-8111-111111111111")
DOC = UUID("22222222-2222-4222-8222-222222222222")
PATH = f"{ORG}/{DOC}/original"
TOKEN = "caller-jwt-canary-0001"
KEY = "sb_publishable_test-canary"
BODY_CANARY = "storage-body-canary-9931"
MIGRATIONS = Path(__file__).resolve().parents[4] / "supabase" / "migrations"

Handler = Callable[[httpx.Request], httpx.Response]


def client_with(handler: Handler) -> StorageClient:
    return StorageClient.create(
        "http://storage.test", publishable_key=KEY, transport=httpx.MockTransport(handler)
    )


def error_body(status: str | int, error: str = "Error") -> bytes:
    return json.dumps(
        {"statusCode": status, "error": error, "message": BODY_CANARY, "code": "X"}
    ).encode()


def respond(status: int, content: bytes = b"{}") -> Handler:
    return lambda _request: httpx.Response(status, content=content)


async def upload(storage: StorageClient, path: str = PATH) -> None:
    await storage.upload(
        token=TOKEN,
        org_id=ORG,
        document_id=DOC,
        storage_path=path,
        data=b"%PDF-1.7 data",
        mime="application/pdf",
    )


# --- requests -----------------------------------------------------------------------------


async def test_upload_sends_caller_jwt_publishable_key_and_no_upsert() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"Key": f"documents/{PATH}"})

    storage = client_with(handler)
    await upload(storage)
    await storage.aclose()

    (request,) = seen
    assert request.method == "POST"
    assert request.url.path == f"/storage/v1/object/{STORAGE_BUCKET}/{PATH}"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["apikey"] == KEY
    assert request.headers["x-upsert"] == "false"


async def test_upload_sends_raw_bytes_with_derived_mime() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    await upload(client_with(handler))
    assert seen[0].content == b"%PDF-1.7 data"
    assert seen[0].headers["content-type"] == "application/pdf"


async def test_path_must_equal_org_doc_original() -> None:
    called: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        return httpx.Response(200)

    storage = client_with(handler)
    for bad in (f"{ORG}/{DOC}/other", f"{DOC}/{ORG}/original", f"../{PATH}"):
        with pytest.raises(StorageError) as caught:
            await upload(storage, bad)
        assert (caught.value.status, caught.value.code) == (500, "internal_error")
    assert called == []


def test_no_env_proxy_and_no_redirects() -> None:
    storage = StorageClient.create("http://storage.test", publishable_key=KEY)
    assert storage.http.follow_redirects is False
    assert storage.http._trust_env is False
    assert storage.http.base_url == httpx.URL("http://storage.test/storage/v1/")


async def test_redirect_is_not_followed() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://evil.test/steal"})

    with pytest.raises(StorageError) as caught:
        await upload(client_with(handler))
    assert caught.value.code == "internal_error"
    assert len(seen) == 1


# --- upload status mapping ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        ("403", (500, "internal_error")),
        (403, (500, "internal_error")),
        ("401", (500, "internal_error")),
        ("404", (500, "internal_error")),
        ("413", (413, "file_too_large")),
        ("415", (500, "internal_error")),
        ("429", (503, "storage_unavailable")),
        ("500", (503, "storage_unavailable")),
        ("418", (500, "internal_error")),
    ],
)
async def test_status_from_400_body(status_code: str | int, expected: tuple[int, str]) -> None:
    with pytest.raises(StorageError) as caught:
        await upload(client_with(respond(400, error_body(status_code))))
    assert (caught.value.status, caught.value.code) == expected


@pytest.mark.parametrize("content", [b"not json", b"[]", b'{"statusCode": "abc"}', b"{}"])
async def test_unparsable_400_body_is_internal(content: bytes) -> None:
    with pytest.raises(StorageError) as caught:
        await upload(client_with(respond(400, content)))
    assert (caught.value.status, caught.value.code) == (500, "internal_error")


async def test_409_already_exists_is_error_duplicate() -> None:
    with pytest.raises(ObjectExistsError):
        await upload(client_with(respond(400, error_body("409", "Duplicate"))))


async def test_409_code_key_already_exists_alone_is_internal() -> None:
    content = json.dumps({"statusCode": "409", "error": "Other", "code": "KeyAlreadyExists"})
    with pytest.raises(StorageError) as caught:
        await upload(client_with(respond(400, content.encode())))
    assert caught.value.code == "internal_error"


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_5xx_is_unavailable_with_retry_after(status: int) -> None:
    with pytest.raises(StorageError) as caught:
        await upload(client_with(respond(status)))
    assert (caught.value.status, caught.value.code) == (503, "storage_unavailable")
    assert caught.value.retry_after is not None and caught.value.retry_after > 0


@pytest.mark.parametrize("error", [httpx.ConnectError("x"), httpx.ReadTimeout("x")])
async def test_timeout_and_connection_errors_are_unavailable(error: Exception) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise error

    with pytest.raises(StorageError) as caught:
        await upload(client_with(handler))
    assert (caught.value.status, caught.value.code) == (503, "storage_unavailable")


async def test_body_never_logged_or_raised() -> None:
    big = error_body("403") + b" " * 100_000
    with structlog.testing.capture_logs() as logs, pytest.raises(StorageError) as caught:
        await upload(client_with(respond(400, big)))
    text = repr(logs) + repr(caught.value) + str(caught.value)
    for canary in (BODY_CANARY, TOKEN, KEY, PATH):
        assert canary not in text
    assert logs and logs[0]["event"] == "storage.error"
    assert set(logs[0]) <= {"event", "log_level", "op", "status"}


# --- read-back ----------------------------------------------------------------------------


async def test_read_back_is_streamed_hashed_and_capped() -> None:
    seen: list[httpx.Request] = []
    data = b"%PDF-1.7 " + b"z" * 300_000

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=data)

    sha = await client_with(handler).read_back_sha256(
        token=TOKEN, org_id=ORG, document_id=DOC, storage_path=PATH
    )
    assert sha == hashlib.sha256(data).hexdigest()
    (request,) = seen
    assert request.method == "GET"
    assert request.url.path == f"/storage/v1/object/authenticated/{STORAGE_BUCKET}/{PATH}"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["apikey"] == KEY


async def test_read_back_bypasses_the_cdn_cache_with_a_fresh_nonce() -> None:
    """16b: hosted, Smart CDN caches an authenticated download per user until the JWT
    expires. A unique query string is the documented bypass (smart-cdn docs, `cacheNonce`):
    the read-back hashes what storage holds now, and leaves no cache entry anyone reuses."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=b"%PDF-1.7 data")

    storage = client_with(handler)
    for _ in range(2):
        await storage.read_back_sha256(token=TOKEN, org_id=ORG, document_id=DOC, storage_path=PATH)
    await storage.aclose()

    nonces = []
    for request in seen:
        query = request.url.params
        assert list(query.keys()) == ["cacheNonce"]
        assert re.fullmatch(r"[0-9a-f]{32}", query["cacheNonce"])
        nonces.append(query["cacheNonce"])
    assert nonces[0] != nonces[1]


async def test_read_back_over_the_cap_never_matches_a_capped_file() -> None:
    data = b"a" * (MAX_FILE_BYTES + 5000)
    sha = await client_with(respond(200, data)).read_back_sha256(
        token=TOKEN, org_id=ORG, document_id=DOC, storage_path=PATH
    )
    assert sha != hashlib.sha256(data[:MAX_FILE_BYTES]).hexdigest()
    assert sha == hashlib.sha256(data[: MAX_FILE_BYTES + 1]).hexdigest()


@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        ("403", (409, "upload_incomplete")),
        ("404", (409, "upload_incomplete")),
        ("401", (500, "internal_error")),
        ("500", (503, "storage_unavailable")),
    ],
)
async def test_read_back_status_mapping(status_code: str, expected: tuple[int, str]) -> None:
    with pytest.raises(StorageError) as caught:
        await client_with(respond(400, error_body(status_code))).read_back_sha256(
            token=TOKEN, org_id=ORG, document_id=DOC, storage_path=PATH
        )
    assert (caught.value.status, caught.value.code) == expected


# --- constants ----------------------------------------------------------------------------


def test_bucket_constant_matches_migrations() -> None:
    sql = "\n".join(p.read_text(encoding="utf-8") for p in sorted(MIGRATIONS.glob("*.sql")))
    buckets = set(re.findall(r"bucket_id\s*=\s*'([^']+)'", sql))
    assert buckets == {STORAGE_BUCKET}


# --- mutant round (T10): bounded reads and exact success ----------------------------------


class Endless:
    """An endless response body that counts how many chunks were pulled."""

    def __init__(self, chunk: bytes) -> None:
        self.chunk = chunk
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            self.pulled += 1
            yield self.chunk


async def test_endless_object_read_back_stops_at_the_cap() -> None:
    stream = Endless(b"a" * 65536)
    storage = client_with(lambda _request: httpx.Response(200, content=stream))
    async with asyncio.timeout(30):
        sha = await storage.read_back_sha256(
            token=TOKEN, org_id=ORG, document_id=DOC, storage_path=PATH
        )
    assert sha == hashlib.sha256(b"a" * (MAX_FILE_BYTES + 1)).hexdigest()
    assert stream.pulled == (MAX_FILE_BYTES + 1) // 65536 + 1


async def test_endless_error_body_is_read_at_most_4_kib() -> None:
    stream = Endless(b" " * 1024)
    storage = client_with(lambda _request: httpx.Response(400, content=stream))
    with pytest.raises(StorageError) as caught:
        async with asyncio.timeout(10):
            await upload(storage)
    assert (caught.value.status, caught.value.code) == (500, "internal_error")
    assert stream.pulled == ERROR_BODY_LIMIT // 1024


async def test_error_body_over_4_kib_is_not_parsed() -> None:
    # Valid JSON saying 403, padded past the limit: cut at 4 KiB it no longer parses, so
    # the read-back gives 500 and not the 409 that a parsed 403 would give.
    padded = json.dumps({"statusCode": "403", "pad": "x" * ERROR_BODY_LIMIT}).encode()
    with pytest.raises(StorageError) as caught:
        await client_with(respond(400, padded)).read_back_sha256(
            token=TOKEN, org_id=ORG, document_id=DOC, storage_path=PATH
        )
    assert (caught.value.status, caught.value.code) == (500, "internal_error")


@pytest.mark.parametrize("status", [201, 202, 204])
async def test_upload_success_is_200_only(status: int) -> None:
    with pytest.raises(StorageError) as caught:
        await upload(client_with(respond(status)))
    assert (caught.value.status, caught.value.code) == (500, "internal_error")
