"""Supabase Storage, as the caller (M1 PR 13, plan D4; ADR 0013).

The API uploads with the caller's own JWT and the publishable key, so the bucket's INSERT
policy decides (owner, pending row, path, size, type); `x-upsert: false` always. The
read-back (D1) uses the same identity through `GET /object/authenticated`, the only
operation the SELECT policy lets through (owner decision 2026-12-14, R2) with the info that
the hosted Smart CDN may send first (16b, migration 20261229140006). Each read-back carries
a fresh `cacheNonce` query string. Hosted (16b step 7c, 2026-12-30), a nonce read by
`hosted_storage_check` was a MISS and a plain read with the same JWT then a HIT, so the
nonce is evidently not part of the bytes' cache key; after confirm, nonce reads were
refused. This read-back reached storage-api as a direct GET; whether it leaves a copy is
unknown. A cached copy can only be of the one object at the path (insert-only, a path per
document), and `confirm_upload` compares the hash with the registered one (ADR 0013 "16b
fix").

storage-api answers most errors as HTTP 400 with the real status in the body's
`statusCode`, a string (P2). The body is read at most 4 KiB, parsed and dropped: it can
echo the path or a message, so it is never logged or put in an exception. Only the
operation and the real status are logged.
"""

import hashlib
import secrets
from typing import Final, Literal
from uuid import UUID

import httpx
import structlog

from app.extraction.inputs.limits import MAX_FILE_BYTES
from app.storage_errors import ERROR_BODY_LIMIT as ERROR_BODY_LIMIT  # re-exported (PR 13 tests)
from app.storage_errors import error_body as _error_body
from app.storage_errors import real_status as _real_status

log = structlog.get_logger(__name__)

STORAGE_BUCKET: Final = "documents"
UNAVAILABLE_RETRY_AFTER_SECONDS: Final = 5
CONNECT_TIMEOUT_SECONDS: Final = 5.0
REQUEST_TIMEOUT_SECONDS: Final = 60.0
CACHE_NONCE_BYTES: Final = 16

Op = Literal["upload", "read_back"]


class StorageError(Exception):
    """A storage call that failed: the API's status and code, never storage's body."""

    def __init__(self, status: int, code: str, *, retry_after: int | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.retry_after = retry_after


class ObjectExistsError(Exception):
    """The upload found an object at the path already (`error` "Duplicate"): read back."""


def _internal() -> StorageError:
    return StorageError(500, "internal_error")


def _unavailable() -> StorageError:
    return StorageError(503, "storage_unavailable", retry_after=UNAVAILABLE_RETRY_AFTER_SECONDS)


def _checked_path(org_id: UUID, document_id: UUID, storage_path: str) -> str:
    """`register_document`'s path, re-checked: it must be exactly <org>/<doc>/original."""
    if storage_path != f"{org_id}/{document_id}/original":
        raise _internal()
    return storage_path


def _map_failure(op: Op, status: int, error_name: str | None) -> Exception:
    if status == 429 or status >= 500:
        return _unavailable()
    if op == "upload":
        if status == 409 and error_name == "Duplicate":
            return ObjectExistsError()
        if status == 413:
            return StorageError(413, "file_too_large")
        # 401/403 (a policy refusal or a JWT that expired since our own check), 404, 415,
        # another 409, a redirect: none is the caller's to fix (Q-PR13-10).
        return _internal()
    if status in (403, 404):
        # Not the caller's object, or gone: nothing is confirmed (D1.2).
        return StorageError(409, "upload_incomplete")
    return _internal()


class StorageClient:
    def __init__(self, http: httpx.AsyncClient, publishable_key: str) -> None:
        self.http = http
        self._publishable_key = publishable_key

    @classmethod
    def create(
        cls,
        supabase_url: str,
        *,
        publishable_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "StorageClient":
        http = httpx.AsyncClient(
            base_url=f"{supabase_url.rstrip('/')}/storage/v1/",
            # No proxy or CA bundle from the environment can see the caller's JWT.
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            transport=transport,
        )
        return cls(http, publishable_key)

    async def aclose(self) -> None:
        await self.http.aclose()

    def _headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}", "apikey": self._publishable_key}

    async def _fail(self, op: Op, response: httpx.Response) -> Exception:
        status, error_name = _real_status(response.status_code, await _error_body(response))
        log.warning("storage.error", op=op, status=status)
        return _map_failure(op, status, error_name)

    async def upload(
        self,
        *,
        token: str,
        org_id: UUID,
        document_id: UUID,
        storage_path: str,
        data: bytes,
        mime: str,
    ) -> None:
        """Stores the raw bytes. Raises ObjectExistsError (read back) or StorageError."""
        path = _checked_path(org_id, document_id, storage_path)
        headers = {**self._headers(token), "x-upsert": "false", "Content-Type": mime}
        try:
            async with self.http.stream(
                "POST", f"object/{STORAGE_BUCKET}/{path}", content=data, headers=headers
            ) as response:
                if response.status_code == 200:
                    return
                raise await self._fail("upload", response)
        except httpx.TransportError:
            log.warning("storage.error", op="upload", status=None)
            raise _unavailable() from None

    async def read_back_sha256(
        self, *, token: str, org_id: UUID, document_id: UUID, storage_path: str
    ) -> str:
        """The SHA-256 of the object at the path, read as the caller (D1).

        Reading stops after MAX_FILE_BYTES + 1 bytes: an object over the cap then hashes
        to something no accepted upload can have, so `confirm_upload` records a mismatch.
        """
        path = _checked_path(org_id, document_id, storage_path)
        hasher = hashlib.sha256()
        remaining = MAX_FILE_BYTES + 1
        try:
            async with self.http.stream(
                "GET",
                f"object/authenticated/{STORAGE_BUCKET}/{path}",
                params={"cacheNonce": secrets.token_hex(CACHE_NONCE_BYTES)},
                headers=self._headers(token),
            ) as response:
                if response.status_code != 200:
                    raise await self._fail("read_back", response)
                async for chunk in response.aiter_bytes():
                    piece = chunk[:remaining]
                    hasher.update(piece)
                    remaining -= len(piece)
                    if remaining == 0:
                        break
        except httpx.TransportError:
            log.warning("storage.error", op="read_back", status=None)
            raise _unavailable() from None
        return hasher.hexdigest()
