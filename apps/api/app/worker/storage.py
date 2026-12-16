"""The worker's storage access (PR 14 plan D2, D2a, D3; ADR 0013 "Storage", OD6).

Only the worker reaches storage with SUPABASE_SECRET_KEY (ADR 0013, P4; dev only), and
only at two paths, both built from a claim's ids: the original (`documents`) and the parse
record (`parses`). The functions take ids, never paths. The API never imports this module
(D2a, tests/test_secret_key_scope.py).

Error mapping (the real status from a 400's `statusCode`, P1; the body read at most 4 KiB
and dropped, never logged):

| Real status               | Download            | Parse record get / put        |
|---------------------------|---------------------|-------------------------------|
| 404                       | source_missing      | get: absent; put: internal_error |
| 401 / 403                 | storage_auth        | storage_auth                  |
| other 4xx                 | source_missing      | internal_error                |
| 429 / 5xx / transport     | storage_unavailable | storage_unavailable           |
| anything else (3xx, ...)  | internal_error      | internal_error                |
"""

import hashlib
from typing import Final, Literal
from uuid import UUID

import httpx
import structlog
from pydantic import SecretStr

from app.extraction.inputs.limits import MAX_FILE_BYTES
from app.extraction.parse_record import PARSE_RECORD_MAX_BYTES, PARSE_RECORD_MIME
from app.storage_errors import error_body, real_status
from app.worker.errors import INTERNAL_ERROR, STORAGE_AUTH, JobError

log = structlog.get_logger(__name__)

SOURCE_BUCKET: Final = "documents"
PARSE_BUCKET: Final = "parses"
CONNECT_TIMEOUT_SECONDS: Final = 5.0
REQUEST_TIMEOUT_SECONDS: Final = 60.0
STORAGE_UNAVAILABLE: Final = "storage_unavailable"
SOURCE_MISSING: Final = "source_missing"
SOURCE_MISMATCH: Final = "source_mismatch"

Op = Literal["download", "get_parse", "put_parse"]

__all__ = [
    "PARSE_BUCKET",
    "PARSE_RECORD_MAX_BYTES",
    "PARSE_RECORD_MIME",
    "SOURCE_BUCKET",
    "WorkerStorage",
    "parse_path",
    "source_path",
]


def source_path(org_id: UUID, document_id: UUID) -> str:
    return f"{org_id}/{document_id}/original"


def parse_path(org_id: UUID, document_id: UUID) -> str:
    return f"{org_id}/{document_id}/parse.v1.json"


def _code(op: Op, status: int) -> str:
    if status == 429 or status >= 500:
        return STORAGE_UNAVAILABLE
    if status in (401, 403):
        return STORAGE_AUTH
    if 400 <= status < 500:
        return SOURCE_MISSING if op == "download" else INTERNAL_ERROR
    return INTERNAL_ERROR


class WorkerStorage:
    def __init__(self, http: httpx.AsyncClient, secret_key: SecretStr) -> None:
        self.http = http
        self.__key = secret_key

    def __repr__(self) -> str:
        return "WorkerStorage()"

    @classmethod
    def create(
        cls,
        supabase_url: str,
        secret_key: SecretStr,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "WorkerStorage":
        http = httpx.AsyncClient(
            base_url=f"{supabase_url.rstrip('/')}/storage/v1/",
            # No proxy or CA bundle from the environment ever sees the secret key.
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(REQUEST_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS),
            transport=transport,
        )
        return cls(http, secret_key)

    async def aclose(self) -> None:
        await self.http.aclose()

    def _headers(self) -> dict[str, str]:
        key = self.__key.get_secret_value()
        return {"apikey": key, "Authorization": f"Bearer {key}"}

    async def _status(self, op: Op, response: httpx.Response) -> int:
        """The real status of a failed call, logged with the operation only (no body)."""
        status, _error_name = real_status(response.status_code, await error_body(response))
        log.warning("worker.storage_error", op=op, status=status)
        return status

    async def _read_capped(self, response: httpx.Response, cap: int) -> bytes:
        buffer = bytearray()
        async for chunk in response.aiter_bytes():
            buffer += chunk[: cap + 1 - len(buffer)]
            if len(buffer) > cap:
                break
        return bytes(buffer)

    async def download_original(
        self, *, org_id: UUID, document_id: UUID, storage_path: str, sha256: str
    ) -> bytes:
        """The original's bytes, proven to be the uploaded file (ADR 0013, `sec` M2).

        The path is rebuilt from the ids and must equal the document's (else internal_error);
        reading stops after MAX_FILE_BYTES + 1; a longer body or another SHA-256 is
        `source_mismatch`, and nothing is returned to be parsed.
        """
        path = source_path(org_id, document_id)
        if path != storage_path:
            log.error("worker.path_mismatch", document_id=str(document_id))
            raise JobError(INTERNAL_ERROR)
        try:
            async with self.http.stream(
                "GET", f"object/authenticated/{SOURCE_BUCKET}/{path}", headers=self._headers()
            ) as response:
                if response.status_code != 200:
                    raise JobError(_code("download", await self._status("download", response)))
                data = await self._read_capped(response, MAX_FILE_BYTES)
        except httpx.TransportError:
            log.warning("worker.storage_error", op="download", status=None)
            raise JobError(STORAGE_UNAVAILABLE) from None
        if len(data) > MAX_FILE_BYTES or hashlib.sha256(data).hexdigest() != sha256:
            log.error("worker.source_mismatch", document_id=str(document_id))
            raise JobError(SOURCE_MISMATCH)
        return data

    async def get_parse_record(self, *, org_id: UUID, document_id: UUID) -> bytes | None:
        """The stored record, or None when there is none (404) or it is over the limit."""
        path = parse_path(org_id, document_id)
        try:
            async with self.http.stream(
                "GET", f"object/authenticated/{PARSE_BUCKET}/{path}", headers=self._headers()
            ) as response:
                if response.status_code != 200:
                    status = await self._status("get_parse", response)
                    if status == 404:
                        return None
                    raise JobError(_code("get_parse", status))
                data = await self._read_capped(response, PARSE_RECORD_MAX_BYTES)
        except httpx.TransportError:
            log.warning("worker.storage_error", op="get_parse", status=None)
            raise JobError(STORAGE_UNAVAILABLE) from None
        return None if len(data) > PARSE_RECORD_MAX_BYTES else data

    async def put_parse_record(self, *, org_id: UUID, document_id: UUID, data: bytes) -> None:
        """Writes (or overwrites, `x-upsert: true`) the record (ADR 0014 keep-or-overwrite)."""
        path = parse_path(org_id, document_id)
        headers = {**self._headers(), "x-upsert": "true", "Content-Type": PARSE_RECORD_MIME}
        try:
            async with self.http.stream(
                "POST", f"object/{PARSE_BUCKET}/{path}", content=data, headers=headers
            ) as response:
                if response.status_code != 200:
                    raise JobError(_code("put_parse", await self._status("put_parse", response)))
        except httpx.TransportError:
            log.warning("worker.storage_error", op="put_parse", status=None)
            raise JobError(STORAGE_UNAVAILABLE) from None
