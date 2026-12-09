"""The `documents` bucket and its INSERT policy against the real storage-api (M1 PR 10, P5).

Turns the owner's probe (plan `m1-pr10.md`, T1-T10) into a regression test: real GoTrue
users, uploads with their own JWT exactly as PR 13's API will send them (`x-upsert: false`),
and the two signed-URL uploads the bucket row itself must refuse (owner decision on
Q-PR10-4: a signed upload skips RLS, so only the bucket's limits apply).

Storage answers errors as HTTP 400 with the real status in the body's `statusCode`. Bodies
are never logged or put in an assertion message (they can echo the path; ADR 0014).

Needs `supabase start` with storage-api and the env vars of the ci.yml `db` job.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import structlog

from app.extraction.inputs.limits import MAX_FILE_BYTES
from tests.integration_support import require_env

pytestmark = pytest.mark.integration

PASSWORD = "Integration-Passw0rd!"
BUCKET = "documents"
PDF = b"%PDF-1.4\n%pdf-bytes\n"
log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Env:
    admin_db: str
    supabase_url: str
    publishable_key: str
    secret_key: str


@dataclass(frozen=True)
class User:
    id: UUID
    token: str


@dataclass(frozen=True)
class World:
    env: Env
    uploader: User
    other: User
    outsider: User
    org_a: UUID
    org_b: UUID
    register: Callable[[UUID, User], Awaitable[str]]


@pytest.fixture
def env() -> Env:
    return Env(
        admin_db=require_env("INTEGRATION_DATABASE_URL"),
        supabase_url=require_env("INTEGRATION_SUPABASE_URL").rstrip("/"),
        publishable_key=require_env("INTEGRATION_SUPABASE_PUBLISHABLE_KEY"),
        secret_key=require_env("INTEGRATION_SUPABASE_SECRET_KEY"),
    )


async def _create_user(client: httpx.AsyncClient, env: Env, email: str) -> User:
    created = await client.post(
        "/auth/v1/admin/users",
        headers={"apikey": env.secret_key},
        json={"email": email, "password": PASSWORD, "email_confirm": True},
    )
    created.raise_for_status()
    session = await client.post(
        "/auth/v1/token?grant_type=password",
        headers={"apikey": env.publishable_key},
        json={"email": email, "password": PASSWORD},
    )
    session.raise_for_status()
    return User(id=UUID(created.json()["id"]), token=session.json()["access_token"])


async def _delete_user(client: httpx.AsyncClient, env: Env, user_id: UUID) -> None:
    response = await client.delete(
        f"/auth/v1/admin/users/{user_id}", headers={"apikey": env.secret_key}
    )
    if response.status_code not in (200, 204, 404):
        log.warning("integration.user_cleanup_failed", status=response.status_code)


async def _delete_objects(client: httpx.AsyncClient, env: Env, org_ids: list[UUID]) -> None:
    # Through the Storage API with the secret key: a direct SQL DELETE is blocked (F2) and
    # would leave the file behind.
    conn = await asyncpg.connect(env.admin_db)
    try:
        rows = await conn.fetch(
            "select name from storage.objects where bucket_id = $1"
            " and split_part(name, '/', 1) = any($2::text[])",
            BUCKET,
            [str(org_id) for org_id in org_ids],
        )
    finally:
        await conn.close()
    if not rows:
        return
    response = await client.request(
        "DELETE",
        f"/storage/v1/object/{BUCKET}",
        headers={"apikey": env.secret_key, "Authorization": f"Bearer {env.secret_key}"},
        json={"prefixes": [row["name"] for row in rows]},
    )
    if response.status_code != 200:
        log.warning("integration.object_cleanup_failed", status=response.status_code)


async def _delete_orgs(env: Env, org_ids: list[UUID]) -> None:
    conn = await asyncpg.connect(env.admin_db)
    try:
        await conn.execute("delete from public.organizations where id = any($1::uuid[])", org_ids)
    finally:
        await conn.close()


@pytest.fixture
async def world(env: Env) -> AsyncIterator[World]:
    """Org A (uploader + another reviewer) and org B (outsider); everything is removed after."""
    async with AsyncExitStack() as cleanup:
        client = await cleanup.enter_async_context(
            httpx.AsyncClient(base_url=env.supabase_url, timeout=60)
        )
        suffix = uuid4().hex[:10]
        users: list[User] = []
        for label in ("uploader", "other", "outsider"):
            user = await _create_user(client, env, f"it-storage-{label}-{suffix}@integration.test")
            cleanup.push_async_callback(_delete_user, client, env, user.id)
            users.append(user)
        uploader, other, outsider = users

        org_a, org_b = uuid4(), uuid4()
        conn = await cleanup.enter_async_context(_Connection(env.admin_db))
        await conn.execute(
            "insert into public.organizations (id, name, slug) values"
            " ($1, 'Storage IT A', $3), ($2, 'Storage IT B', $4)",
            org_a,
            org_b,
            f"it-storage-a-{suffix}",
            f"it-storage-b-{suffix}",
        )
        cleanup.push_async_callback(_delete_orgs, env, [org_a, org_b])
        cleanup.push_async_callback(_delete_objects, client, env, [org_a, org_b])
        await conn.execute(
            "insert into public.memberships (org_id, user_id, role) values"
            " ($1, $3, 'reviewer'), ($1, $4, 'reviewer'), ($2, $5, 'reviewer')",
            org_a,
            org_b,
            uploader.id,
            other.id,
            outsider.id,
        )

        counter = iter(range(1, 1000))

        async def register(org_id: UUID, user: User) -> str:
            # As register_document leaves it: awaiting_upload, path built from the ids.
            document_id = uuid4()
            path = f"{org_id}/{document_id}/original"
            await conn.execute(
                "insert into public.documents"
                " (id, org_id, storage_path, mime, sha256, size_bytes, original_filename,"
                "  uploaded_by)"
                " values ($1, $2, $3, 'application/pdf', $4, $5, 'po.pdf', $6)",
                document_id,
                org_id,
                path,
                f"{next(counter):064x}",
                len(PDF),
                user.id,
            )
            return path

        yield World(env, uploader, other, outsider, org_a, org_b, register)


class _Connection:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: asyncpg.Connection | None = None

    async def __aenter__(self) -> asyncpg.Connection:
        self._conn = await asyncpg.connect(self._dsn)
        return self._conn

    async def __aexit__(self, *_: object) -> None:
        if self._conn is not None:
            await self._conn.close()


def _storage_status(response: httpx.Response) -> int:
    """The real status: storage-api wraps errors in a 400 with `statusCode` in the body."""
    if response.status_code != 400:
        return response.status_code
    try:
        return int(response.json()["statusCode"])
    except (ValueError, KeyError, TypeError):
        return response.status_code


async def _upload(
    world: World,
    user: User,
    path: str,
    body: bytes = PDF,
    content_type: str = "application/pdf",
    upsert: bool = False,
) -> int:
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
        response = await client.post(
            f"/storage/v1/object/{BUCKET}/{path}",
            headers={
                "Authorization": f"Bearer {user.token}",
                "apikey": world.env.publishable_key,
                "Content-Type": content_type,
                "x-upsert": "true" if upsert else "false",
            },
            content=body,
        )
    return _storage_status(response)


async def _signed_upload(
    world: World, user: User, path: str, body: bytes, content_type: str
) -> tuple[int, int]:
    """(status of signing, status of the upload through the signed URL)."""
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=120) as client:
        signed = await client.post(
            f"/storage/v1/object/upload/sign/{BUCKET}/{path}",
            headers={
                "Authorization": f"Bearer {user.token}",
                "apikey": world.env.publishable_key,
            },
        )
        if signed.status_code != 200:
            return _storage_status(signed), 0
        upload = await client.put(
            f"/storage/v1{signed.json()['url']}",
            headers={"apikey": world.env.publishable_key, "Content-Type": content_type},
            content=body,
        )
    return 200, _storage_status(upload)


async def _object(world: World, path: str) -> asyncpg.Record | None:
    conn = await asyncpg.connect(world.env.admin_db)
    try:
        return await conn.fetchrow(
            "select owner_id, metadata from storage.objects where bucket_id = $1 and name = $2",
            BUCKET,
            path,
        )
    finally:
        await conn.close()


async def test_a_plain_upload_to_the_own_pending_path_passes_once(world: World) -> None:
    path = await world.register(world.org_a, world.uploader)

    assert await _upload(world, world.uploader, path) == 200
    # PR 13's resume signal (T5); an upsert is refused (T6).
    assert await _upload(world, world.uploader, path) == 409
    assert await _upload(world, world.uploader, path, upsert=True) == 403

    stored = await _object(world, path)
    assert stored is not None
    assert stored["owner_id"] == str(world.uploader.id)
    metadata = stored["metadata"]
    assert '"size"' in metadata  # written by completeUpload, read by confirm_upload (F4)
    assert '"mimetype": "application/pdf"' in metadata


async def test_an_upsert_to_a_new_path_is_refused(world: World) -> None:
    path = await world.register(world.org_a, world.uploader)

    assert await _upload(world, world.uploader, path, upsert=True) == 403  # T7
    assert await _object(world, path) is None


async def test_a_mime_type_outside_the_bucket_list_is_refused(world: World) -> None:
    path = await world.register(world.org_a, world.uploader)

    assert await _upload(world, world.uploader, path, content_type="image/gif") == 415  # T8
    assert await _object(world, path) is None


async def test_nobody_else_can_upload_into_a_pending_path(world: World) -> None:
    mine = await world.register(world.org_a, world.uploader)
    in_b = await world.register(world.org_b, world.outsider)

    # Another reviewer of the same org (sec N1), and an upload into another org's prefix.
    assert await _upload(world, world.other, mine) == 403
    assert await _upload(world, world.uploader, in_b) == 403
    assert await _object(world, mine) is None
    assert await _object(world, in_b) is None


async def test_signed_url_uploads_are_bounded_by_the_bucket_row(world: World) -> None:
    oversize = await world.register(world.org_a, world.uploader)
    wrong_type = await world.register(world.org_a, world.uploader)

    # Signing passes the INSERT policy; the upload itself then skips RLS (F5), so these
    # two refusals come from the bucket's file_size_limit and allowed_mime_types.
    signed, uploaded = await _signed_upload(
        world, world.uploader, oversize, b"\0" * (MAX_FILE_BYTES + 1), "application/pdf"
    )
    assert (signed, uploaded) == (200, 413)
    signed, uploaded = await _signed_upload(world, world.uploader, wrong_type, PDF, "image/gif")
    assert (signed, uploaded) == (200, 415)

    assert await _object(world, oversize) is None
    assert await _object(world, wrong_type) is None


async def test_another_member_cannot_sign_an_upload_into_a_pending_path(world: World) -> None:
    mine = await world.register(world.org_a, world.uploader)

    signed, _ = await _signed_upload(world, world.other, mine, PDF, "application/pdf")
    assert signed == 403
