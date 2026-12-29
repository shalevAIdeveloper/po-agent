"""Shared fixtures for the storage and upload integration tests (M1 PR 10, PR 13).

Real GoTrue users, orgs inserted as `postgres`, and storage calls with the users' own JWTs.
Everything a test creates (users, orgs with their documents and jobs, objects) is removed
afterwards. Storage answers errors as HTTP 400 with the real status in the body's
`statusCode`; bodies are never logged or put in an assertion message (they can echo the
path; ADR 0014).

Needs `supabase start` with storage-api and the env vars of the ci.yml `db` job.
"""

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import structlog

from tests.integration_support import require_env

PASSWORD = "Integration-Passw0rd!"
BUCKET = "documents"
# Every bucket a test can leave objects in: the originals and the worker's parse records
# (M1 PR 14, P5).
CLEANUP_BUCKETS = (BUCKET, "parses")
PDF = b"%PDF-1.4\n%pdf-bytes\n"
log = structlog.get_logger(__name__)


@dataclass(frozen=True)
class Env:
    admin_db: str
    api_db: str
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
    # A pending document as register_document leaves it; returns its storage path.
    register: Callable[[UUID, User], Awaitable[str]]
    # The same with given bytes (their real SHA-256 and size); returns (document id, path).
    register_bytes: Callable[[UUID, User, bytes], Awaitable[tuple[UUID, str]]]


@pytest.fixture
def env() -> Env:
    return Env(
        admin_db=require_env("INTEGRATION_DATABASE_URL"),
        api_db=require_env("INTEGRATION_API_DATABASE_URL"),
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
    for bucket in CLEANUP_BUCKETS:
        conn = await asyncpg.connect(env.admin_db)
        try:
            rows = await conn.fetch(
                "select name from storage.objects where bucket_id = $1"
                " and split_part(name, '/', 1) = any($2::text[])",
                bucket,
                [str(org_id) for org_id in org_ids],
            )
        finally:
            await conn.close()
        if not rows:
            continue
        response = await client.request(
            "DELETE",
            f"/storage/v1/object/{bucket}",
            headers={"apikey": env.secret_key, "Authorization": f"Bearer {env.secret_key}"},
            json={"prefixes": [row["name"] for row in rows]},
        )
        if response.status_code != 200:
            log.warning(
                "integration.object_cleanup_failed", bucket=bucket, status=response.status_code
            )


async def _delete_orgs(env: Env, org_ids: list[UUID]) -> None:
    # Documents, jobs and extractions go with the org (on delete cascade), so no queued job
    # is left for PR 12's queue tests (P6).
    conn = await asyncpg.connect(env.admin_db)
    try:
        await conn.execute("delete from public.organizations where id = any($1::uuid[])", org_ids)
    finally:
        await conn.close()


# storage-api v1.112.1 (supabase/storage-api-version) ran this migration; the CLI's default
# v1.72.1 never does. On the old version the info operation has another name and the 16b
# tests fail with a 404 that looks like a policy bug (qa, 2026-12-29).
PINNED_STORAGE_MIGRATION = "objects-current-version-index"


async def require_pinned_storage(conn: asyncpg.Connection) -> None:
    found = await conn.fetchval(
        "select count(*) from storage.migrations where name = $1", PINNED_STORAGE_MIGRATION
    )
    if not found:
        pytest.fail(
            "Local storage-api is older than supabase/storage-api-version: pin it and reset"
            " (docs/runbooks/supabase-project.md, Notes).",
            pytrace=False,
        )


class Connection:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._conn: asyncpg.Connection | None = None

    async def __aenter__(self) -> asyncpg.Connection:
        self._conn = await asyncpg.connect(self._dsn)
        return self._conn

    async def __aexit__(self, *_: object) -> None:
        if self._conn is not None:
            await self._conn.close()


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
        conn = await cleanup.enter_async_context(Connection(env.admin_db))
        await require_pinned_storage(conn)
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

        async def insert(org_id: UUID, user: User, sha256: str, size: int) -> tuple[UUID, str]:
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
                sha256,
                size,
                user.id,
            )
            return document_id, path

        async def register(org_id: UUID, user: User) -> str:
            _document_id, path = await insert(org_id, user, f"{next(counter):064x}", len(PDF))
            return path

        async def register_bytes(org_id: UUID, user: User, data: bytes) -> tuple[UUID, str]:
            return await insert(org_id, user, hashlib.sha256(data).hexdigest(), len(data))

        yield World(env, uploader, other, outsider, org_a, org_b, register, register_bytes)


def storage_status(response: httpx.Response) -> int:
    """The real status: storage-api wraps errors in a 400 with `statusCode` in the body."""
    if response.status_code != 400:
        return response.status_code
    try:
        return int(response.json()["statusCode"])
    except (ValueError, KeyError, TypeError):
        return response.status_code


def user_headers(world: World, user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {user.token}", "apikey": world.env.publishable_key}


async def upload(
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
                **user_headers(world, user),
                "Content-Type": content_type,
                "x-upsert": "true" if upsert else "false",
            },
            content=body,
        )
    return storage_status(response)


async def stored_object(world: World, path: str) -> asyncpg.Record | None:
    conn = await asyncpg.connect(world.env.admin_db)
    try:
        return await conn.fetchrow(
            "select owner_id, metadata from storage.objects where bucket_id = $1 and name = $2",
            BUCKET,
            path,
        )
    finally:
        await conn.close()


async def object_bytes(world: World, path: str) -> bytes:
    """The stored bytes, read with the secret key (test-side check only)."""
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
        response = await client.get(
            f"/storage/v1/object/{BUCKET}/{path}",
            headers={
                "apikey": world.env.secret_key,
                "Authorization": f"Bearer {world.env.secret_key}",
            },
        )
    assert response.status_code == 200, storage_status(response)
    return response.content


async def confirm_as(world: World, user: User, document_id: UUID, object_sha256: str) -> str:
    """`private.confirm_upload` as `user` (role authenticated, their claims); its status."""
    conn = await asyncpg.connect(world.env.admin_db)
    try:
        async with conn.transaction():
            await conn.execute(
                "select set_config('role', 'authenticated', true),"
                " set_config('request.jwt.claims', $1, true)",
                json.dumps({"sub": str(user.id), "role": "authenticated"}),
            )
            row = await conn.fetchrow(
                "select c.status from private.confirm_upload($1, $2, $3) c",
                await conn.fetchval(
                    "select d.org_id from public.documents d where d.id = $1", document_id
                ),
                document_id,
                object_sha256,
            )
    finally:
        await conn.close()
    assert row is not None
    return str(row["status"])
