"""Hosted storage checks for 16b (M1 PR 16a T8; run by the owner, never by agents or CI).

Two members in two orgs (an "uploader" and an "outsider") check, on the hosted project,
what the local pgTAP and integration tests prove locally:
- **R9** cross-org: the outsider can't create an object under the uploader's org (and the
  reverse), and no member reads, signs, lists or opens a public URL of an object that is
  no longer pending; the API answers 404 across orgs.
- **M1-STORAGE-DRIFT**: the uploader reads its own pending object back (200, same SHA-256)
  and the API's resume of that upload confirms it (`received`), not 409 `upload_incomplete`.
- **Signed-upload lifetime** (PR 10 `sec` L-1): `exp - iat` of a signed upload token, which
  must be 7200 s (only the number is printed, never the token).
- `--parses-document <id>` (**M1-PARSES-HOSTED**, after extraction is on): no member reads,
  signs, lists or opens a public URL of that document's `parses/<org>/<id>/parse.v1.json`.

The pending document needs one database call: no public route leaves a document in
`awaiting_upload`. The tool makes it exactly as the API does, over the `po_api` session
pooler string (hidden prompt; dev project or local only) as `authenticated` with the
uploader's own token claims, so it has no power beyond the deployed API's (Q-PR16a-9).
The document it creates stays in the uploader's org, confirmed and queued: once extraction
is on, the worker extracts it (one live call). Run it in the "Smoke B" org, never in the
org the deployed smoke will use.

Usage (from apps/api, PowerShell): see docs/runbooks/supabase-project.md §4c.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import ssl
import sys
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx

from app.db import RLS_CLAIMS
from tools._operator import (
    LOCAL_HOSTS,
    ToolError,
    check_origin,
    check_publishable_key,
    client,
    describe_secret_input,
    hidden_prompt,
    json_body,
    sign_in,
)
from tools.check_api_role import WEAK_SSLMODES, tls_context
from tools.rerun_document import DEV_PROJECT_REF, is_dev_project

BUCKET: Final = "documents"
PARSES_BUCKET: Final = "parses"
FIXTURE: Final = (
    Path(__file__).resolve().parents[1]
    / "evals"
    / "fixtures"
    / "pdf_two_column_header"
    / "source.pdf"
)
MIME: Final = "application/pdf"
EXPECTED_LIFETIME_SECONDS: Final = 7200
# register_document's daily cap argument, as the deployed API passes it (railway.ts).
DAILY_LIMIT: Final = 200
CONNECT_TIMEOUT_SECONDS: Final = 15.0
REGISTER_SQL: Final = (
    "select r.document_id, r.status from private.register_document($1, $2, $3, $4, $5, $6) r"
)


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool
    detail: str

    def line(self) -> str:
        return f"{'PASS' if self.ok else 'FAIL'} {self.name:<44} {self.detail}"


@dataclass(frozen=True, slots=True)
class Member:
    token: str = field(repr=False)
    org_id: UUID

    def headers(self, key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "apikey": key}


@dataclass(frozen=True, slots=True)
class DbTarget:
    url: str = field(repr=False)
    host: str
    ssl_context: ssl.SSLContext | None = field(default=None, compare=False, repr=False)


def storage_status(response: httpx.Response) -> int:
    """storage-api wraps errors in a 400 with the real status in the body's `statusCode`."""
    if response.status_code != 400:
        return response.status_code
    try:
        return int(json_body(response)["statusCode"])
    except (KeyError, TypeError, ValueError):
        return 400


def refused(response: httpx.Response) -> bool:
    return not 200 <= response.status_code < 300


def token_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT we were just given (no verification needed: we only read it)."""
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError):
        raise ToolError("A token had an unexpected format.") from None
    if not isinstance(claims, dict):
        raise ToolError("A token had an unexpected format.")
    return claims


def resolve_db_target(url: str, confirmed: Collection[str], ca_file: str | None) -> DbTarget:
    """The `po_api` string: dev project or local only; errors never contain it."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    user = unquote(parts.username or "")
    if parts.scheme not in ("postgres", "postgresql") or not host:
        raise ToolError("Expected a postgresql:// connection string.")
    if user.split(".", 1)[0] != "po_api":
        raise ToolError("Use the `po_api` connection string (session pooler).")
    if not parts.password:
        raise ToolError("The connection string has no password.")
    sslmode = (parse_qs(parts.query).get("sslmode") or [""])[0].lower()
    if sslmode in WEAK_SSLMODES:
        raise ToolError(f"sslmode={sslmode} would allow an unencrypted connection; remove it.")
    if host in LOCAL_HOSTS:
        return DbTarget(url=url.strip(), host=host)
    if not is_dev_project(host, user, role="po_api"):
        raise ToolError(
            f"Only the dev project ({DEV_PROJECT_REF}) or a local stack is allowed for the "
            "database step. Nothing was sent."
        )
    if host not in confirmed:
        raise ToolError(f"Database host is {host}. Add --confirm-host {host} to confirm it.")
    if not ca_file:
        raise ToolError("Hosted targets need --ca-file <Supabase CA certificate>.")
    return DbTarget(url=url.strip(), host=host, ssl_context=tls_context(ca_file))


async def register_pending(target: DbTarget, member: Member, data: bytes) -> UUID:
    """`private.register_document` as `authenticated` with the member's own claims."""
    claims = {k: v for k, v in token_claims(member.token).items() if k in RLS_CLAIMS}
    try:
        conn = await asyncpg.connect(
            target.url,
            timeout=CONNECT_TIMEOUT_SECONDS,
            statement_cache_size=0,
            ssl=target.ssl_context if target.ssl_context is not None else False,
        )
    except Exception as error:  # by type only: details can name the user or host
        raise ToolError(f"Could not connect to the database ({type(error).__name__}).") from None
    try:
        async with conn.transaction():
            await conn.execute(
                "select set_config('role', 'authenticated', true),"
                " set_config('request.jwt.claims', $1, true)",
                json.dumps(claims, default=str),
            )
            row = await conn.fetchrow(
                REGISTER_SQL,
                member.org_id,
                hashlib.sha256(data).hexdigest(),
                MIME,
                len(data),
                "storage-check.pdf",
                DAILY_LIMIT,
            )
    except asyncpg.PostgresError as error:
        raise ToolError(
            f"register_document failed ({getattr(error, 'sqlstate', None) or 'error'})."
        ) from None
    finally:
        await conn.close()
    if row is None or row["status"] != "awaiting_upload":
        raise ToolError(
            "This org already has the check's file (its document isn't pending). "
            "Use another org (the check needs a pending document)."
        )
    return UUID(str(row["document_id"]))


Register = Callable[[DbTarget, Member, bytes], UUID]


def _register(target: DbTarget, member: Member, data: bytes) -> UUID:
    return asyncio.run(register_pending(target, member, data))


class Checker:
    def __init__(
        self,
        storage: httpx.Client,
        api: httpx.Client,
        key: str,
        register: Register = _register,
    ) -> None:
        self.storage = storage
        self.api = api
        self.key = key
        self.register = register
        self.results: list[Check] = []

    def record(self, name: str, ok: bool, detail: str) -> bool:
        check = Check(name, ok, detail)
        self.results.append(check)
        print(check.line(), flush=True)
        return ok

    def call(self, member: Member, method: str, url: str, **kwargs: Any) -> httpx.Response:
        headers = {**member.headers(self.key), **kwargs.pop("headers", {})}
        try:
            return self.storage.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as error:
            raise ToolError(f"Storage request failed ({type(error).__name__}).") from None

    def api_call(
        self, member: Member, method: str, url: str, org: UUID, **kwargs: Any
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {member.token}", "X-Org-Id": str(org)}
        try:
            return self.api.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as error:
            raise ToolError(f"API request failed ({type(error).__name__}).") from None

    def put_object(self, member: Member, path: str, bucket: str = BUCKET) -> httpx.Response:
        # Each bucket's own allowed type, so a refusal comes from the policy, not the MIME
        # filter (`parses` takes application/json only).
        json_bucket = bucket == PARSES_BUCKET
        return self.call(
            member,
            "POST",
            f"/storage/v1/object/{bucket}/{path}",
            headers={
                "Content-Type": "application/json" if json_bucket else MIME,
                "x-upsert": "false",
            },
            content=b'{"v": 1}' if json_bucket else b"%PDF-1.4\n%storage-check\n",
        )

    def reads_refused(self, member: Member, label: str, bucket: str, path: str) -> None:
        """Read, sign, list and public URL: every one refused or empty for `member`."""
        get = self.call(member, "GET", f"/storage/v1/object/authenticated/{bucket}/{path}")
        self.record(f"{label}: read refused", refused(get), f"HTTP {storage_status(get)}")
        sign = self.call(
            member, "POST", f"/storage/v1/object/sign/{bucket}/{path}", json={"expiresIn": 60}
        )
        self.record(f"{label}: sign refused", refused(sign), f"HTTP {storage_status(sign)}")
        prefix, name = path.rsplit("/", 1)
        listed = self.call(
            member, "POST", f"/storage/v1/object/list/{bucket}", json={"prefix": prefix + "/"}
        )
        hidden = refused(listed) or name not in listed.text
        self.record(f"{label}: list shows nothing", hidden, f"HTTP {storage_status(listed)}")
        public = self.call(member, "GET", f"/storage/v1/object/public/{bucket}/{path}")
        self.record(
            f"{label}: public URL refused", refused(public), f"HTTP {storage_status(public)}"
        )

    def storage_checks(self, uploader: Member, outsider: Member, db: DbTarget, data: bytes) -> None:
        document_id = self.register(db, uploader, data)
        path = f"{uploader.org_id}/{document_id}/original"
        self.record("pending document registered (po_api, own claims)", True, str(document_id))

        signed = self.call(uploader, "POST", f"/storage/v1/object/upload/sign/{BUCKET}/{path}")
        url = str(json_body(signed).get("url") or "")
        token = url.split("token=", 1)[1] if "token=" in url else ""
        if not self.record(
            "signed upload URL created",
            signed.status_code == 200 and bool(token),
            f"HTTP {storage_status(signed)}",
        ):
            raise ToolError("Can't continue without a signed upload URL.")
        claims = token_claims(token)
        lifetime = int(claims.get("exp", 0)) - int(claims.get("iat", 0))
        self.record(
            "signed upload lifetime is 7200 s",
            lifetime == EXPECTED_LIFETIME_SECONDS,
            f"exp - iat = {lifetime} s",
        )
        try:
            put = self.storage.put(
                f"/storage/v1{url}",
                content=data,
                headers={"Content-Type": MIME, "x-upsert": "false"},
            )
        except httpx.HTTPError as error:
            raise ToolError(f"Signed upload failed ({type(error).__name__}).") from None
        if not self.record(
            "bytes uploaded through the signed URL",
            put.status_code == 200,
            f"HTTP {storage_status(put)}",
        ):
            raise ToolError("Can't continue without the pending object.")

        own = self.call(uploader, "GET", f"/storage/v1/object/authenticated/{BUCKET}/{path}")
        same = own.status_code == 200 and own.content == data
        self.record("drift: own pending object reads back", same, f"HTTP {storage_status(own)}")
        sign = self.call(
            uploader, "POST", f"/storage/v1/object/sign/{BUCKET}/{path}", json={"expiresIn": 60}
        )
        self.record(
            "drift: own pending object can't be signed",
            refused(sign),
            f"HTTP {storage_status(sign)}",
        )

        # R9 before the confirm: the pending path and a fresh path in each other's org.
        into_pending = self.put_object(outsider, path)
        self.record(
            "R9: outsider can't write the pending path",
            refused(into_pending),
            f"HTTP {storage_status(into_pending)}",
        )
        fresh = f"{uploader.org_id}/{uuid4()}/original"
        into_org = self.put_object(outsider, fresh)
        self.record(
            "R9: outsider can't write into the org",
            refused(into_org),
            f"HTTP {storage_status(into_org)}",
        )
        reverse = self.put_object(uploader, f"{outsider.org_id}/{uuid4()}/original")
        self.record(
            "R9: uploader can't write into the other org",
            refused(reverse),
            f"HTTP {storage_status(reverse)}",
        )
        self.reads_refused(outsider, "R9 outsider, pending object", BUCKET, path)

        resumed = self.api_call(
            uploader,
            "POST",
            "/documents",
            uploader.org_id,
            files={"file": ("storage-check.pdf", data, MIME)},
        )
        body = json_body(resumed)
        ok = (
            resumed.status_code in (200, 201)
            and body.get("id") == str(document_id)
            and body.get("status") == "received"
        )
        detail = f"HTTP {resumed.status_code}"
        if not ok and isinstance(body.get("detail"), str) and len(body["detail"]) <= 64:
            detail += f" {body['detail']}"
        self.record("drift: the API resume confirms the upload", ok, detail)

        self.reads_refused(uploader, "R9 uploader, confirmed object", BUCKET, path)
        self.reads_refused(outsider, "R9 outsider, confirmed object", BUCKET, path)
        for org in (outsider.org_id, uploader.org_id):
            seen = self.api_call(outsider, "GET", f"/documents/{document_id}", org)
            which = "own" if org == outsider.org_id else "other"
            self.record(
                f"R9: API hides the document (X-Org-Id {which})",
                seen.status_code in (403, 404),
                f"HTTP {seen.status_code}",
            )

    def parses_checks(self, uploader: Member, outsider: Member, document_id: UUID) -> None:
        path = f"{uploader.org_id}/{document_id}/parse.v1.json"
        state = self.api_call(uploader, "GET", f"/documents/{document_id}", uploader.org_id)
        status = json_body(state).get("status")
        if not self.record(
            "parses: the document exists and was extracted",
            state.status_code == 200 and status in ("extracted", "failed"),
            f"HTTP {state.status_code} {status if isinstance(status, str) else '-'}",
        ):
            raise ToolError("Pick a document of the uploader's org that the worker processed.")
        self.reads_refused(uploader, "parses uploader", PARSES_BUCKET, path)
        self.reads_refused(outsider, "parses outsider", PARSES_BUCKET, path)
        write = self.put_object(
            uploader, f"{uploader.org_id}/{uuid4()}/parse.v1.json", bucket=PARSES_BUCKET
        )
        # 415 would mean the type filter answered first: not proof of the policy.
        status = storage_status(write)
        self.record(
            "parses: a member can't write", refused(write) and status != 415, f"HTTP {status}"
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.hosted_storage_check",
        description="R9, M1-STORAGE-DRIFT, upload lifetime and parses checks (owner only).",
        allow_abbrev=False,
    )
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--supabase-url", required=True)
    parser.add_argument("--publishable-key", required=True, help="sb_publishable_... (public)")
    parser.add_argument("--uploader-email", required=True, help="member of --uploader-org")
    parser.add_argument("--uploader-org", required=True, help='e.g. the "Smoke B" org id')
    parser.add_argument("--outsider-email", required=True, help="member of --outsider-org only")
    parser.add_argument("--outsider-org", required=True)
    parser.add_argument("--confirm-host", action="append", default=[])
    parser.add_argument("--ca-file", help="Supabase CA certificate (database step, hosted)")
    parser.add_argument(
        "--parses-document", help="only the parses checks, for this processed document id"
    )
    return parser


def _uuid(value: str, name: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError:
        raise ToolError(f"{name} must be a UUID.") from None
    return parsed


def main(
    argv: list[str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    transport: httpx.BaseTransport | None = None,
    register: Register = _register,
) -> int:
    args = _parser().parse_args(argv)
    if prompt_secret is None:
        prompt_secret = hidden_prompt()
    try:
        confirmed = {host.strip().lower() for host in args.confirm_host}

        def origin(url: str, name: str) -> str:
            host = (urlsplit(url.strip()).hostname or "").lower()
            return check_origin(url, host if host in confirmed else None, name)

        api_url = origin(args.api_url, "--api-url")
        supabase_url = origin(args.supabase_url, "--supabase-url")
        key = check_publishable_key(args.publishable_key)
        uploader_org = _uuid(args.uploader_org, "--uploader-org")
        outsider_org = _uuid(args.outsider_org, "--outsider-org")
        if uploader_org == outsider_org:
            raise ToolError("The two orgs must differ.")
        parses_document = (
            _uuid(args.parses_document, "--parses-document") if args.parses_document else None
        )
        data = FIXTURE.read_bytes()
        if prompt_secret is None:
            raise ToolError("Run this interactively: it asks for passwords.")
        db: DbTarget | None = None
        if parses_document is None:
            raw = prompt_secret("`po_api` session-pooler connection string (input hidden): ")
            print(
                f"received {len(raw)} chars, starts with postgresql://: "
                f"{'yes' if raw.strip().startswith(('postgresql://', 'postgres://')) else 'no'}"
            )
            db = resolve_db_target(raw, confirmed, args.ca_file)
        members: list[Member] = []
        with client(supabase_url, transport) as auth:
            for label, email, org in (
                ("uploader", args.uploader_email, uploader_org),
                ("outsider", args.outsider_email, outsider_org),
            ):
                password = prompt_secret(f"Password of the {label} (input hidden): ")
                print(describe_secret_input(password))
                members.append(Member(sign_in(auth, key, email.strip(), password), org))
        uploader, outsider = members
        if token_claims(uploader.token).get("sub") == token_claims(outsider.token).get("sub"):
            raise ToolError("Uploader and outsider must be two different users.")
        with client(supabase_url, transport) as storage, client(api_url, transport) as api:
            checker = Checker(storage, api, key, register)
            if db is None and parses_document is not None:
                checker.parses_checks(uploader, outsider, parses_document)
            elif db is not None:
                checker.storage_checks(uploader, outsider, db, data)
    except ToolError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    failed = [c for c in checker.results if not c.ok]
    print(
        f"Result: {len(checker.results) - len(failed)}/{len(checker.results)} passed"
        + (f", {len(failed)} FAILED" if failed else "")
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
