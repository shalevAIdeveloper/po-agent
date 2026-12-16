"""tools/rerun_document.py against the local stack (M1 PR 16a T6).

The real tool (`main`, its own connection as `postgres`) calls the real
`private.admin_rerun_document`: a failed document gets a new queued job and one audit row;
the refusals write nothing. Needs INTEGRATION_DATABASE_URL (ci.yml `db` job). The org (and
with it the documents and jobs) and the user are deleted afterwards; audit rows are
append-only and stay behind in the throwaway database, as in test_add_member_integration.
The tool runs its own event loop, so these tests are synchronous.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import pytest

from tests.integration_support import require_env
from tools import rerun_document as tool

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class Docs:
    admin_db: str
    org: UUID
    failed: UUID
    received: UUID
    mismatch: UUID
    live_job: UUID


async def _setup(admin_db: str, org: UUID, user: UUID, suffix: str) -> Docs:
    ids = [uuid4() for _ in range(4)]
    conn = await asyncpg.connect(admin_db)
    try:
        await conn.execute(
            "insert into auth.users (id, email, aud, role)"
            " values ($1, $2, 'authenticated', 'authenticated')",
            user,
            f"it-rerun-{suffix}@integration.test",
        )
        await conn.execute(
            "insert into public.organizations (id, name, slug) values ($1, 'Rerun IT', $2)",
            org,
            f"it-rerun-{suffix}",
        )
        for n, doc in enumerate(ids, start=1):
            await conn.execute(
                "insert into public.documents"
                " (id, org_id, storage_path, mime, sha256, size_bytes, original_filename,"
                "  uploaded_by)"
                " values ($1, $2, $3, 'application/pdf', $4, 100, 'po.pdf', $5)",
                doc,
                org,
                f"{org}/{doc}/original",
                f"{n:064x}",
                user,
            )
        failed, received, mismatch, live_job = ids
        await conn.execute(
            "update public.documents set status = 'received' where id = any($1::uuid[])",
            [failed, received, live_job],
        )
        await conn.execute(
            "insert into public.jobs (org_id, document_id) values ($1, $2)", org, live_job
        )
        await conn.execute(
            "update public.documents set status = 'failed', error_code = 'llm_timeout'"
            " where id = any($1::uuid[])",
            [failed, live_job],
        )
        await conn.execute(
            "update public.documents set status = 'failed', error_code = 'upload_mismatch'"
            " where id = $1",
            mismatch,
        )
    finally:
        await conn.close()
    return Docs(admin_db, org, failed, received, mismatch, live_job)


async def _teardown(admin_db: str, org: UUID, user: UUID) -> None:
    conn = await asyncpg.connect(admin_db)
    try:
        await conn.execute("delete from public.organizations where id = $1", org)
        await conn.execute("delete from auth.users where id = $1", user)
    finally:
        await conn.close()


async def _fetch(admin_db: str, sql: str, *args: Any) -> list[asyncpg.Record]:
    conn = await asyncpg.connect(admin_db)
    try:
        return list(await conn.fetch(sql, *args))
    finally:
        await conn.close()


@pytest.fixture
def docs() -> Iterator[Docs]:
    admin_db = require_env("INTEGRATION_DATABASE_URL")
    org, user, suffix = uuid4(), uuid4(), uuid4().hex[:10]
    try:
        yield asyncio.run(_setup(admin_db, org, user, suffix))
    finally:
        asyncio.run(_teardown(admin_db, org, user))


def _run(docs: Docs, document: UUID, actor: str = " owner@example.com ") -> int:
    return tool.main(
        ["--document", str(document), "--actor", actor, "--reason", "  provider outage  "],
        prompt_secret=lambda _p: docs.admin_db,
        ask=lambda _p: "y",
    )


def _audit(docs: Docs) -> list[asyncpg.Record]:
    return asyncio.run(
        _fetch(
            docs.admin_db,
            "select actor, reason, details from private.admin_audit_log"
            " where action = 'rerun_document' and org_id = $1",
            docs.org,
        )
    )


def _state(docs: Docs, document: UUID) -> tuple[str, str | None, list[str]]:
    rows = asyncio.run(
        _fetch(
            docs.admin_db,
            "select d.status, d.error_code, j.status as job"
            " from public.documents d left join public.jobs j on j.document_id = d.id"
            " where d.id = $1 order by j.created_at",
            document,
        )
    )
    return rows[0]["status"], rows[0]["error_code"], [r["job"] for r in rows if r["job"]]


def test_a_failed_document_is_queued_again_with_one_audit_row(
    docs: Docs, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(docs, docs.failed) == 0
    out = capsys.readouterr().out
    assert "Document status: failed, error code: llm_timeout" in out
    assert f"Re-run queued: document {docs.failed}" in out
    assert _state(docs, docs.failed) == ("received", None, ["queued"])
    audit = _audit(docs)
    assert len(audit) == 1
    assert (audit[0]["actor"], audit[0]["reason"]) == ("owner@example.com", "provider outage")
    assert str(docs.failed) in audit[0]["details"]


@pytest.mark.parametrize("which", ["received", "mismatch", "live_job"])
def test_refusals_change_nothing_and_write_no_audit_row(
    docs: Docs, which: str, capsys: pytest.CaptureFixture[str]
) -> None:
    document = getattr(docs, which)
    before = _state(docs, document)
    assert _run(docs, document) == 1
    assert "Not rerunnable" in capsys.readouterr().err
    assert _state(docs, document) == before
    assert _audit(docs) == []


def test_an_unknown_id_is_refused_before_the_call(
    docs: Docs, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(docs, uuid4()) == 1
    assert "No document with that id" in capsys.readouterr().err
    assert _audit(docs) == []


def test_declining_changes_nothing(docs: Docs) -> None:
    code = tool.main(
        ["--document", str(docs.failed), "--actor", "owner", "--reason", "retry"],
        prompt_secret=lambda _p: docs.admin_db,
        ask=lambda _p: "n",
    )
    assert code == 0
    assert _state(docs, docs.failed) == ("failed", "llm_timeout", [])
    assert _audit(docs) == []
