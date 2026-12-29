"""tools/hosted_storage_check.py against the local stack: the positive control (M1 PR 16a T9).

Every check must pass locally, where pgTAP and the PR 10/13/14 integration tests already
prove the same rules; a check that failed here would be broken, not a finding. Real
GoTrue users and storage-api, the real `po_api` database step, and the real API
(`create_app` behind a sync TestClient). Needs the env vars of the ci.yml `db` job. Users,
orgs (with their documents and jobs) and objects are removed afterwards.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from dataclasses import dataclass
from typing import cast
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import db
from app.config import Settings
from app.main import create_app
from tests.integration.storage_support import (
    PASSWORD,
    Env,
    _create_user,
    _delete_objects,
    _delete_orgs,
    _delete_user,
)
from tests.integration_support import require_env
from tools import hosted_storage_check as tool
from tools._operator import ToolError, client, sign_in

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Stack:
    env: Env
    uploader_email: str
    outsider_email: str
    uploader_org: UUID
    outsider_org: UUID


async def _setup(env: Env, suffix: str) -> tuple[list[UUID], Stack]:
    emails = [f"it-hsc-{label}-{suffix}@integration.test" for label in ("up", "out")]
    async with httpx.AsyncClient(base_url=env.supabase_url, timeout=60) as gotrue:
        users = [await _create_user(gotrue, env, email) for email in emails]
    orgs = [uuid4(), uuid4()]
    conn = await asyncpg.connect(env.admin_db)
    try:
        await conn.execute(
            "insert into public.organizations (id, name, slug) values"
            " ($1, 'HSC up', $3), ($2, 'HSC out', $4)",
            orgs[0],
            orgs[1],
            f"it-hsc-up-{suffix}",
            f"it-hsc-out-{suffix}",
        )
        await conn.execute(
            "insert into public.memberships (org_id, user_id, role) values"
            " ($1, $3, 'reviewer'), ($2, $4, 'reviewer')",
            orgs[0],
            orgs[1],
            users[0].id,
            users[1].id,
        )
    finally:
        await conn.close()
    return [u.id for u in users], Stack(env, emails[0], emails[1], orgs[0], orgs[1])


async def _teardown(env: Env, user_ids: list[UUID], orgs: list[UUID]) -> None:
    async with httpx.AsyncClient(base_url=env.supabase_url, timeout=60) as gotrue:
        await _delete_objects(gotrue, env, orgs)
        await _delete_orgs(env, orgs)
        for user_id in user_ids:
            await _delete_user(gotrue, env, user_id)


@pytest.fixture
def stack() -> Iterator[Stack]:
    env = Env(
        admin_db=require_env("INTEGRATION_DATABASE_URL"),
        api_db=require_env("INTEGRATION_API_DATABASE_URL"),
        supabase_url=require_env("INTEGRATION_SUPABASE_URL").rstrip("/"),
        publishable_key=require_env("INTEGRATION_SUPABASE_PUBLISHABLE_KEY"),
        secret_key=require_env("INTEGRATION_SUPABASE_SECRET_KEY"),
    )
    user_ids, made = asyncio.run(_setup(env, uuid4().hex[:10]))
    try:
        yield made
    finally:
        asyncio.run(_teardown(env, user_ids, [made.uploader_org, made.outsider_org]))


@pytest.fixture
def api(stack: Stack, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    settings = Settings(
        _env_file=None,
        database_url=SecretStr(stack.env.api_db),
        supabase_url=stack.env.supabase_url,
        supabase_publishable_key=stack.env.publishable_key,
        extraction_daily_limit_per_org=50,
    )
    monkeypatch.setattr(db, "get_settings", lambda: settings)
    db.get_engine.cache_clear()
    db.get_sessionmaker.cache_clear()
    with TestClient(create_app(settings), base_url="http://api.test") as test_client:
        yield test_client
    db.get_engine.cache_clear()
    db.get_sessionmaker.cache_clear()


def _members(stack: Stack) -> tuple[tool.Member, tool.Member]:
    with client(stack.env.supabase_url) as auth:
        up = sign_in(auth, stack.env.publishable_key, stack.uploader_email, PASSWORD)
        out = sign_in(auth, stack.env.publishable_key, stack.outsider_email, PASSWORD)
    return tool.Member(up, stack.uploader_org), tool.Member(out, stack.outsider_org)


def test_every_storage_check_passes_locally(
    stack: Stack, api: TestClient, capsys: pytest.CaptureFixture[str]
) -> None:
    uploader, outsider = _members(stack)
    with client(stack.env.supabase_url) as auth:
        second = sign_in(auth, stack.env.publishable_key, stack.uploader_email, PASSWORD)
    renewed = tool.Member(second, stack.uploader_org)
    assert renewed.token != uploader.token
    target = tool.resolve_db_target(stack.env.api_db, set(), None)
    with client(stack.env.supabase_url) as storage:
        checker = tool.Checker(storage, cast(httpx.Client, api), stack.env.publishable_key)
        checker.storage_checks(
            uploader, outsider, target, tool.FIXTURE.read_bytes(), renewed=renewed
        )
    # Locally there is no CDN: every line is a plain PASS (no CACHED, no NOT PROVEN).
    assert [c.line() for c in checker.results if c.status != "PASS"] == []
    names = {c.name for c in checker.results}
    assert "signed upload lifetime is 7200 s" in names
    assert "drift: own pending info (the CDN's first request)" in names
    assert "drift: own pending object reads back (cache bypassed)" in names
    assert "drift: own pending plain read (may seed the cache)" in names
    assert "R9 uploader, confirmed object: read refused (cache bypassed)" in names
    assert "R9 uploader, confirmed object: info refused (cache bypassed)" in names
    assert "R9 uploader (new session), confirmed object: read refused" in names
    assert "drift: the API resume confirms the upload" in names
    assert len(checker.results) >= 20
    out = capsys.readouterr().out
    assert uploader.token not in out and outsider.token not in out


def test_a_second_run_in_the_same_org_stops_with_a_clear_message(
    stack: Stack, api: TestClient
) -> None:
    uploader, outsider = _members(stack)
    target = tool.resolve_db_target(stack.env.api_db, set(), None)
    data = tool.FIXTURE.read_bytes()
    with client(stack.env.supabase_url) as storage:
        tool.Checker(storage, cast(httpx.Client, api), stack.env.publishable_key).storage_checks(
            uploader, outsider, target, data
        )
        with pytest.raises(ToolError, match="already has the check's file"):
            tool.Checker(
                storage, cast(httpx.Client, api), stack.env.publishable_key
            ).storage_checks(uploader, outsider, target, data)


async def _processed_document_with_parse(stack: Stack, user_id: UUID) -> UUID:
    """A failed document plus a parse object put with the secret key (as the worker would)."""
    document_id = uuid4()
    conn = await asyncpg.connect(stack.env.admin_db)
    try:
        await conn.execute(
            "insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes,"
            " original_filename, uploaded_by) values ($1, $2, $3, 'application/pdf', $4, 10,"
            " 'po.pdf', $5)",
            document_id,
            stack.uploader_org,
            f"{stack.uploader_org}/{document_id}/original",
            uuid4().hex * 2,
            user_id,
        )
        await conn.execute(
            "update public.documents set status = 'failed', error_code = 'llm_timeout'"
            " where id = $1",
            document_id,
        )
    finally:
        await conn.close()
    async with httpx.AsyncClient(base_url=stack.env.supabase_url, timeout=60) as storage:
        put = await storage.post(
            f"/storage/v1/object/parses/{stack.uploader_org}/{document_id}/parse.v1.json",
            headers={
                "apikey": stack.env.secret_key,
                "Authorization": f"Bearer {stack.env.secret_key}",
                "Content-Type": "application/json",
            },
            content=json.dumps({"v": 1}).encode(),
        )
        assert put.status_code == 200, put.status_code
    return document_id


def test_every_parses_check_passes_locally(stack: Stack, api: TestClient) -> None:
    uploader, outsider = _members(stack)
    user_id = UUID(tool.token_claims(uploader.token)["sub"])
    document_id = asyncio.run(_processed_document_with_parse(stack, user_id))
    with client(stack.env.supabase_url) as storage:
        checker = tool.Checker(storage, cast(httpx.Client, api), stack.env.publishable_key)
        checker.parses_checks(uploader, outsider, document_id)
    assert [c.line() for c in checker.results if c.status != "PASS"] == []
    assert len(checker.results) == 12  # 16b: info refused, per member
