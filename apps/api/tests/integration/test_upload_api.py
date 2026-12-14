"""The upload API end to end (M1 PR 13 T8): the real API as `po_api` (`create_app` over
ASGITransport), real GoTrue tokens, the real storage-api and the M1 database functions.

Includes `qa`'s test 9 (a real upload, then `confirm_upload`) and `sec` M2 of PR 10 (other
bytes put at the caller's own pending path before the API's upload end `upload_mismatch`).
"""

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import asyncpg
import httpx
import pytest
import structlog
from pydantic import SecretStr

from app import db
from app.config import Settings
from app.main import create_app
from app.services.documents import Storage
from tests.integration.storage_support import (
    Env,
    User,
    World,
    confirm_as,
    object_bytes,
    stored_object,
    upload,
    user_headers,
)

pytestmark = pytest.mark.integration

BOUNDARY = "itboundary5f2c"
X = b"%PDF-1.4\n" + b"A" * 300
Y = b"%PDF-1.4\n" + b"B" * 300  # same size and type as X, other bytes


def multipart(data: bytes, filename: str = "po.pdf") -> tuple[bytes, dict[str, str]]:
    content = (
        (
            f"--{BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            "Content-Type: application/pdf\r\n\r\n"
        ).encode()
        + data
        + f"\r\n--{BOUNDARY}--\r\n".encode()
    )
    return content, {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}


@asynccontextmanager
async def _app(
    env: Env,
    monkeypatch: pytest.MonkeyPatch,
    *,
    daily_limit: int = 50,
    storage: Storage | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(
        _env_file=None,
        database_url=SecretStr(env.api_db),
        supabase_url=env.supabase_url,
        supabase_publishable_key=env.publishable_key,
        extraction_daily_limit_per_org=daily_limit,
    )
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    db.get_engine.cache_clear()
    db.get_sessionmaker.cache_clear()
    app = create_app(settings, storage=storage)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://api.test", timeout=60
        ) as client:
            yield client
    finally:
        if app.state.owned_storage is not None:
            await app.state.owned_storage.aclose()
        await db.dispose_engine()


@pytest.fixture
async def api(env: Env, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    async with _app(env, monkeypatch) as client:
        yield client


async def post(
    api: httpx.AsyncClient, user: User, org_id: UUID, data: bytes, filename: str = "po.pdf"
) -> httpx.Response:
    content, headers = multipart(data, filename)
    return await api.post(
        "/documents",
        content=content,
        headers={**headers, "Authorization": f"Bearer {user.token}", "X-Org-Id": str(org_id)},
    )


async def get(api: httpx.AsyncClient, user: User, org_id: UUID, url: str) -> httpx.Response:
    return await api.get(
        url, headers={"Authorization": f"Bearer {user.token}", "X-Org-Id": str(org_id)}
    )


async def _row(world: World, sql: str, *args: object) -> asyncpg.Record | None:
    conn = await asyncpg.connect(world.env.admin_db)
    try:
        return await conn.fetchrow(sql, *args)
    finally:
        await conn.close()


async def _document(world: World, document_id: UUID | str) -> asyncpg.Record:
    row = await _row(
        world,
        "select d.status, d.error_code, d.sha256, d.uploaded_by, d.storage_path,"
        " (select count(*) from public.jobs j where j.document_id = d.id) as jobs,"
        " (select count(*) from public.jobs j where j.document_id = d.id"
        "   and j.status = 'queued') as queued"
        " from public.documents d where d.id = $1",
        UUID(str(document_id)),
    )
    assert row is not None
    return row


async def _documents_in(world: World, org_id: UUID) -> int:
    row = await _row(world, "select count(*) as n from public.documents where org_id = $1", org_id)
    assert row is not None
    return int(row["n"])


# --- qa test 9 and the resume paths --------------------------------------------------------


async def test_upload_end_to_end_reaches_received_with_one_queued_job(
    api: httpx.AsyncClient, world: World
) -> None:
    response = await post(api, world.uploader, world.org_a, X)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "received" and body["duplicate"] is False

    row = await _document(world, body["id"])
    assert (row["status"], row["jobs"], row["queued"]) == ("received", 1, 1)
    assert row["sha256"] == hashlib.sha256(X).hexdigest()
    assert row["uploaded_by"] == world.uploader.id
    assert await object_bytes(world, row["storage_path"]) == X
    stored = await stored_object(world, row["storage_path"])
    assert stored is not None and stored["owner_id"] == str(world.uploader.id)


async def test_resumed_already_exists_then_confirm(api: httpx.AsyncClient, world: World) -> None:
    # An earlier try stored the object and failed before confirm_upload.
    document_id, path = await world.register_bytes(world.org_a, world.uploader, X)
    assert await upload(world, world.uploader, path, body=X) == 200

    response = await post(api, world.uploader, world.org_a, X)
    assert response.status_code == 201, response.text
    assert response.json()["id"] == str(document_id)
    row = await _document(world, document_id)
    assert (row["status"], row["jobs"]) == ("received", 1)


async def test_swapped_bytes_behind_a_resume_end_upload_mismatch(
    api: httpx.AsyncClient, world: World
) -> None:
    # sec M2 (PR 10): registered for X, then Y (same size and type) put at the path directly.
    document_id, path = await world.register_bytes(world.org_a, world.uploader, X)
    assert await upload(world, world.uploader, path, body=Y) == 200

    response = await post(api, world.uploader, world.org_a, X)
    assert response.status_code == 422
    assert response.json() == {"detail": "upload_mismatch"}
    row = await _document(world, document_id)
    assert (row["status"], row["error_code"], row["jobs"]) == ("failed", "upload_mismatch", 0)


async def test_swapped_bytes_of_another_size_end_upload_mismatch(
    api: httpx.AsyncClient, world: World
) -> None:
    document_id, path = await world.register_bytes(world.org_a, world.uploader, X)
    assert await upload(world, world.uploader, path, body=X + b"extra") == 200

    response = await post(api, world.uploader, world.org_a, X)
    assert response.status_code == 422
    row = await _document(world, document_id)
    assert (row["status"], row["error_code"], row["jobs"]) == ("failed", "upload_mismatch", 0)


class _NoWriteStorage:
    """Reports a stored object without writing one (a storage bug, or a lost write)."""

    async def upload(self, **_kwargs: object) -> None:
        return None

    async def read_back_sha256(self, **_kwargs: object) -> str:
        raise AssertionError("not reached")


async def test_upload_incomplete_then_retry_succeeds(
    env: Env, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _app(env, monkeypatch, storage=_NoWriteStorage()) as broken:
        first = await post(broken, world.uploader, world.org_a, X)
    assert first.status_code == 409
    assert first.json() == {"detail": "upload_incomplete"}
    assert first.headers["Retry-After"] == "2"

    async with _app(env, monkeypatch) as fixed:
        second = await post(fixed, world.uploader, world.org_a, X)
    assert second.status_code == 201, second.text
    row = await _document(world, second.json()["id"])
    assert (row["status"], row["jobs"]) == ("received", 1)


async def test_confirm_is_idempotent_on_received(api: httpx.AsyncClient, world: World) -> None:
    response = await post(api, world.uploader, world.org_a, X)
    document_id = UUID(response.json()["id"])

    sha = hashlib.sha256(X).hexdigest()
    assert await confirm_as(world, world.uploader, document_id, sha) == "received"
    assert await confirm_as(world, world.uploader, document_id, "0" * 64) == "received"
    assert (await _document(world, document_id))["jobs"] == 1


# --- another member's pending upload ------------------------------------------------------


async def test_second_member_cannot_use_first_members_pending(
    api: httpx.AsyncClient, world: World
) -> None:
    document_id, path = await world.register_bytes(world.org_a, world.uploader, X)

    response = await post(api, world.other, world.org_a, X)
    assert response.status_code == 409
    assert response.json() == {"detail": "upload_in_progress"}
    assert str(document_id) not in response.text

    assert await upload(world, world.other, path, body=X) == 403
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
        read = await client.get(
            f"/storage/v1/object/authenticated/documents/{path}",
            headers=user_headers(world, world.other),
        )
    assert read.status_code != 200
    with pytest.raises(asyncpg.PostgresError) as caught:
        await confirm_as(world, world.other, document_id, hashlib.sha256(X).hexdigest())
    assert caught.value.sqlstate == "P0403"
    assert (await _document(world, document_id))["status"] == "awaiting_upload"


async def _age(world: World, document_id: UUID) -> None:
    conn = await asyncpg.connect(world.env.admin_db)
    try:
        await conn.execute(
            "update public.documents set updated_at = now() - interval '4 hours' where id = $1",
            document_id,
        )
    finally:
        await conn.close()


async def test_takeover_after_three_hours_without_object(
    api: httpx.AsyncClient, world: World
) -> None:
    document_id, _path = await world.register_bytes(world.org_a, world.uploader, X)
    await _age(world, document_id)

    response = await post(api, world.other, world.org_a, X)
    assert response.status_code == 201, response.text
    row = await _document(world, document_id)
    assert (row["status"], row["uploaded_by"]) == ("received", world.other.id)


async def test_no_takeover_with_object(api: httpx.AsyncClient, world: World) -> None:
    document_id, path = await world.register_bytes(world.org_a, world.uploader, X)
    assert await upload(world, world.uploader, path, body=X) == 200
    await _age(world, document_id)

    response = await post(api, world.other, world.org_a, X)
    assert response.status_code == 409
    assert response.json() == {"detail": "upload_in_progress"}


# --- duplicates, types, caps, membership --------------------------------------------------


async def test_duplicate_in_same_org_is_200(api: httpx.AsyncClient, world: World) -> None:
    first = await post(api, world.uploader, world.org_a, X)
    again = await post(api, world.other, world.org_a, X)
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"] and again.json()["duplicate"] is True
    assert await _documents_in(world, world.org_a) == 1


async def test_same_file_other_org_is_new_document(api: httpx.AsyncClient, world: World) -> None:
    first = await post(api, world.uploader, world.org_a, X)
    other = await post(api, world.outsider, world.org_b, X)
    assert other.status_code == 201
    assert other.json()["id"] != first.json()["id"]


async def test_duplicate_of_failed_returns_its_error(api: httpx.AsyncClient, world: World) -> None:
    _document_id, path = await world.register_bytes(world.org_a, world.uploader, X)
    assert await upload(world, world.uploader, path, body=Y) == 200
    assert (await post(api, world.uploader, world.org_a, X)).status_code == 422

    again = await post(api, world.uploader, world.org_a, X)
    assert again.status_code == 200
    assert (again.json()["status"], again.json()["error_code"]) == ("failed", "upload_mismatch")


async def test_wrong_magic_bytes_is_415_and_registers_nothing(
    api: httpx.AsyncClient, world: World
) -> None:
    response = await post(api, world.uploader, world.org_a, b"GIF89a" + b"\x00" * 64)
    assert response.status_code == 415
    assert response.json() == {"detail": "unsupported_type"}
    assert await _documents_in(world, world.org_a) == 0


async def test_daily_cap_is_429(env: Env, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    async with _app(env, monkeypatch, daily_limit=2) as capped:
        for n in range(2):
            ok = await post(capped, world.uploader, world.org_a, X + bytes([n]))
            assert ok.status_code == 201, ok.text
        third = await post(capped, world.uploader, world.org_a, X + b"\x09")
    assert third.status_code == 429
    assert third.json() == {"detail": "daily_limit_reached"}
    assert 1 <= int(third.headers["Retry-After"]) <= 86400
    assert await _documents_in(world, world.org_a) == 2


async def test_non_member_is_404(api: httpx.AsyncClient, world: World) -> None:
    response = await post(api, world.outsider, world.org_a, X)
    assert response.status_code == 404
    assert await _documents_in(world, world.org_a) == 0


async def test_get_and_list_under_rls(api: httpx.AsyncClient, world: World) -> None:
    mine = (await post(api, world.uploader, world.org_a, X)).json()
    pending_id, _path = await world.register_bytes(world.org_a, world.other, Y)

    listed = await get(api, world.uploader, world.org_a, "/documents")
    assert listed.status_code == 200
    ids = [document["id"] for document in listed.json()["documents"]]
    assert ids == [mine["id"]]  # another member's pending upload is not listed

    assert (
        await get(api, world.uploader, world.org_a, f"/documents/{pending_id}")
    ).status_code == 404
    assert (
        await get(api, world.uploader, world.org_a, f"/documents/{mine['id']}")
    ).status_code == 200
    other_org = await get(api, world.outsider, world.org_b, f"/documents/{mine['id']}")
    assert other_org.status_code == 404


async def test_no_canary_in_logs_end_to_end(
    api: httpx.AsyncClient, world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    canary_name = "canary-it-name-6620.pdf"
    canary_text = b"canary-it-text-4410"
    data = b"%PDF-1.4\n" + canary_text
    with structlog.testing.capture_logs() as logs:
        ok = await post(api, world.uploader, world.org_a, data, canary_name)
        dup = await post(api, world.uploader, world.org_a, data, canary_name)
    assert (ok.status_code, dup.status_code) == (201, 200)
    captured = capsys.readouterr()
    text = json.dumps(logs, default=str) + captured.out + captured.err
    canaries = [
        canary_name,
        canary_text.decode(),
        hashlib.sha256(data).hexdigest(),
        world.uploader.token,
    ]
    assert [canary for canary in canaries if canary in text] == []
