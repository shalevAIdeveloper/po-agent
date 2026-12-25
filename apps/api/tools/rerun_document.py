"""Re-run one failed document's extraction, audited (ADR 0014 "Operator re-run", M1 PR 16a).

Runs on the operator's machine only; never deployed, never run by agents or CI. Calls
`private.admin_rerun_document`, which sets the document back to `received`, queues a new
job and writes `private.admin_audit_log` in one transaction. No client role may execute
that function (not even `service_role`), so the tool connects as its owner `postgres`
over the project's session pooler, like `set_api_role_password`.

Only the dev project (`ynscpsuhflxyklsfhdei`) or a local stack is accepted, even with
`--confirm-host` (owner, 2026-12-16). The connection string is asked with hidden input and
is never printed or logged, in whole or in part (only the host, once it passed the checks).

Usage (from apps/api, PowerShell):
    uv run python -m tools.rerun_document --document <uuid> --actor you@company.com `
        --reason "Re-run after the provider outage" --confirm-host <pooler host> `
        --ca-file <supabase-ca.crt>
It shows the document's status, error code and org, then asks y/N. A re-run makes a new
extraction: live model calls on the deployed worker (unless the file is refused again).
Runbook: docs/runbooks/rerun-document.md
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import ssl
import sys
import unicodedata
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from typing import Any, Final
from uuid import UUID

import asyncpg

from tools._operator import LOCAL_HOSTS, PgUrl, ToolError, split_pg_url
from tools.check_api_role import tls_context
from tools.set_api_role_password import describe_url_input

# The only hosted project this tool may touch (Railway `dev`'s Supabase project).
DEV_PROJECT_REF: Final = "ynscpsuhflxyklsfhdei"
DEV_DIRECT_HOST: Final = f"db.{DEV_PROJECT_REF}.supabase.co"
POOLER_DOMAIN: Final = ".pooler.supabase.com"
CONNECT_TIMEOUT_SECONDS: Final = 15.0
# private.admin_rerun_document's bounds, after trimming (ADR 0014, the audit table).
ACTOR_MAX: Final = 200
REASON_MIN: Final = 3
REASON_MAX: Final = 500
# Control, format, line/paragraph separators, surrogates, private-use and unassigned
# characters: the audit log stays readable and the text encodes (`sec` PR 16a L4).
_REFUSED_CATEGORIES: Final = frozenset({"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"})

PREFLIGHT_SQL: Final = (
    "select d.status, d.error_code, d.org_id from public.documents d where d.id = $1"
)
RERUN_SQL: Final = (
    "select r.document_id, r.job_id from private.admin_rerun_document($1::uuid, $2, $3) r"
)

# Fixed messages per SQLSTATE; anything else is reported by its class name only.
ERROR_MESSAGES: Final = {
    "P0422": (
        "Not rerunnable: the document isn't failed, failed with upload_mismatch (the file "
        "must be uploaded again, M1-REUPLOAD-AFTER-MISMATCH), already has a live job, or "
        "doesn't exist."
    ),
    "P0400": "Refused by the database: actor or reason out of bounds.",
    "P0425": "Refused by the database: the transaction isn't READ COMMITTED.",
    "42883": "admin_rerun_document is not deployed on this project (migrations not applied?).",
    "3F000": "admin_rerun_document is not deployed on this project (migrations not applied?).",
    "42501": "Permission denied: use the project's `postgres` connection string.",
}


@dataclass(frozen=True, slots=True)
class Target:
    pg: PgUrl = field(repr=False)
    host: str
    ssl_context: ssl.SSLContext | None = field(default=None, compare=False, repr=False)

    @property
    def is_local(self) -> bool:
        return self.host in LOCAL_HOSTS


@dataclass(frozen=True, slots=True)
class Request:
    document_id: UUID
    actor: str
    reason: str


@dataclass(frozen=True, slots=True)
class Preflight:
    status: str
    error_code: str | None
    org_id: UUID


def is_dev_project(host: str, user: str, role: str = "postgres") -> bool:
    """The dev project through its pooler (`<role>.<ref>` @ `*.pooler.supabase.com`) or
    its direct host (`<role>` @ `db.<ref>.supabase.co`). Nothing else that is hosted.
    `hosted_storage_check` uses it for `po_api`."""
    pooler_user = f"{role}.{DEV_PROJECT_REF}"
    if host.endswith(POOLER_DOMAIN) and host.count(".") == 3:
        return user == pooler_user
    return host == DEV_DIRECT_HOST and user in (role, pooler_user)


def resolve_pg_target(
    url: str, role: str, confirmed: Collection[str], ca_file: str | None
) -> Target:
    """A `role` connection string for the dev project or a local stack; nothing else.
    Parsed once (`split_pg_url`); the parts checked here are the parts asyncpg gets.
    Errors never contain the string, its user or its password."""
    pg = split_pg_url(url)
    if pg.user.split(".", 1)[0] != role:
        raise ToolError(f"Use the project's `{role}` connection string (session pooler).")
    if pg.host in LOCAL_HOSTS:
        return Target(pg=pg, host=pg.host)
    if not is_dev_project(pg.host, pg.user, role=role):
        raise ToolError(
            f"Only the dev project ({DEV_PROJECT_REF}) or a local stack is allowed; "
            "this connection string is for another target. Nothing was sent."
        )
    if pg.host not in confirmed:
        raise ToolError(
            f"Target is {pg.host}. Re-run with --confirm-host {pg.host} to confirm the project."
        )
    if not ca_file:
        raise ToolError(
            "Hosted targets need --ca-file <Supabase CA certificate> (verify-full TLS)."
        )
    return Target(pg=pg, host=pg.host, ssl_context=tls_context(ca_file))


async def connect_target(target: Target) -> Any:
    """asyncpg with the checked parts only (never the raw string)."""
    try:
        return await asyncpg.connect(
            **target.pg.connect_kwargs(),
            timeout=CONNECT_TIMEOUT_SECONDS,
            statement_cache_size=0,
            ssl=target.ssl_context if target.ssl_context is not None else False,
        )
    except Exception as error:  # reported by type only: details can name the user or host
        raise ToolError(f"Could not connect ({type(error).__name__}).") from None


def resolve_target(url: str, confirm_host: str | None, ca_file: str | None) -> Target:
    confirmed = {confirm_host.strip().lower()} if confirm_host else set()
    return resolve_pg_target(url, "postgres", confirmed, ca_file)


def _text(name: str, value: str, low: int, high: int) -> str:
    trimmed = value.strip()
    if not low <= len(trimmed) <= high:
        raise ToolError(f"--{name} must be {low}-{high} characters after trimming.")
    if any(unicodedata.category(char) in _REFUSED_CATEGORIES for char in trimmed):
        raise ToolError(f"--{name} must not contain control or invisible format characters.")
    return trimmed


def parse_request(document: str, actor: str, reason: str) -> Request:
    try:
        document_id = UUID(document)
    except ValueError:
        raise ToolError("--document must be a document id (UUID).") from None
    if str(document_id) != document:
        raise ToolError("--document must be the id in lower case with dashes, as shown.")
    return Request(
        document_id=document_id,
        actor=_text("actor", actor, 1, ACTOR_MAX),
        reason=_text("reason", reason, REASON_MIN, REASON_MAX),
    )


Connect = Callable[[Target], Awaitable[Any]]


async def _connect(target: Target) -> Any:
    return await connect_target(target)


def _database_error(error: asyncpg.PostgresError) -> ToolError:
    code = str(getattr(error, "sqlstate", "") or "")
    message = ERROR_MESSAGES.get(code)
    if message is None:
        return ToolError(f"Database error ({type(error).__name__}).")
    return ToolError(message)


async def rerun(
    target: Target,
    request: Request,
    confirm: Callable[[Preflight], bool],
    connect: Connect = _connect,
) -> tuple[UUID, UUID] | None:
    """The preflight, the operator's y/N, then the audited call. None when declined."""
    conn = await connect(target)
    try:
        try:
            row = await conn.fetchrow(PREFLIGHT_SQL, request.document_id)
        except asyncpg.PostgresError as error:
            raise _database_error(error) from None
        if row is None:
            raise ToolError("No document with that id on this project.")
        preflight = Preflight(
            status=str(row["status"]), error_code=row["error_code"], org_id=row["org_id"]
        )
        if not confirm(preflight):
            return None
        try:
            async with conn.transaction(isolation="read_committed"):
                result = await conn.fetchrow(
                    RERUN_SQL, request.document_id, request.actor, request.reason
                )
        except asyncpg.PostgresError as error:
            raise _database_error(error) from None
        if result is None:
            raise ToolError("Unexpected empty answer from admin_rerun_document.")
        return result["document_id"], result["job_id"]
    finally:
        await conn.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.rerun_document",
        description="Re-run one failed document's extraction (audited; dev project only).",
        allow_abbrev=False,
    )
    parser.add_argument("--document", required=True, help="the failed document's id")
    parser.add_argument("--actor", required=True, help="who is running this (your email)")
    parser.add_argument("--reason", required=True, help="why (stored in the audit log)")
    parser.add_argument("--confirm-host", help="required for the hosted dev project")
    parser.add_argument("--ca-file", help="Supabase CA certificate (required when hosted)")
    return parser


def _ask_yes(preflight: Preflight, ask: Callable[[str], str]) -> bool:
    print(
        f"Document status: {preflight.status}, error code: {preflight.error_code or 'none'}, "
        f"org: {preflight.org_id}"
    )
    print("A re-run creates a new extraction: the deployed worker makes live model calls.")
    return ask("Re-run it? [y/N] ").strip().lower() in ("y", "yes")


def main(
    argv: list[str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    ask: Callable[[str], str] | None = None,
    connect: Connect = _connect,
) -> int:
    args = _parser().parse_args(argv)
    if prompt_secret is None and sys.stdin.isatty():
        prompt_secret = getpass.getpass
    if ask is None and sys.stdin.isatty():
        ask = input
    try:
        request = parse_request(args.document, args.actor, args.reason)
        if prompt_secret is None or ask is None:
            raise ToolError("Run this interactively: it asks for the connection string.")
        raw_url = prompt_secret(
            "`postgres` session-pooler connection string of the dev project (input hidden): "
        ).strip()
        print(describe_url_input(raw_url))
        target = resolve_target(raw_url, args.confirm_host, args.ca_file)
        print(f"Target: {target.host}")
        answer = asyncio.run(rerun(target, request, lambda p: _ask_yes(p, ask), connect))
    except ToolError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # fixed text only (`sec` PR 16a L5): never the details
        print(f"error: unexpected failure ({type(error).__name__}).", file=sys.stderr)
        return 1
    if answer is None:
        print("Not re-run (declined).")
        return 0
    document_id, job_id = answer
    print(f"Re-run queued: document {document_id}, job {job_id}. Audit row written.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
