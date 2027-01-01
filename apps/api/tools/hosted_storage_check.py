"""Hosted storage checks for 16b (M1 PR 16a T8; run by the owner, never by agents or CI).

Two members in two orgs (an "uploader" and an "outsider") check, on the hosted project,
what the local pgTAP and integration tests prove locally:
- **R9** cross-org: the outsider can't create an object under the uploader's org (and the
  reverse), and no member reads, signs, lists or opens a public URL of an object that is
  no longer pending; the API answers 404 across orgs.
- **M1-STORAGE-DRIFT**: the uploader reads its own pending object back (200, same SHA-256)
  and the API's resume of that upload confirms it (`received`), not 409 `upload_incomplete`.
  The info request (what the hosted Smart CDN asks storage-api first, 16b) and the GET
  (with a fresh `cacheNonce`, as the API sends it) are reported on separate lines.
- **Proof of the refusals** (16b): a refusal only means something when the same request
  works for the uploader. If the own pending read fails, every refusal that depends on it
  prints `NOT PROVEN`; if the API's resume doesn't confirm, so do the confirmed-object ones.
  Either fails the run.
- **The CDN cache after confirm** (ADR 0013): while pending, the uploader also makes one
  plain read (no nonce), the residual scenario (hosted, the nonce read before it already
  leaves a copy that read hits: the nonce isn't part of the cache key). After confirm, the
  uploader's plain read and plain info must be refused; a 200 prints `CACHED` only with
  the CDN's proof (`cf-cache-status` HIT or STALE) and a held control, else it is a FAIL.
  The same two with a fresh nonce must always be refused, and so must a plain read with a
  second session of the uploader that was never used before (CACHED there: the cache is
  per user, not per JWT). The outsider is never excused by the cache.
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
import re
import secrets
import sys
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx

from app.db import RLS_CLAIMS
from tools._operator import (
    ToolError,
    check_origin,
    check_publishable_key,
    client,
    describe_secret_input,
    hidden_prompt,
    json_body,
    sign_in,
)
from tools.rerun_document import Target, connect_target, resolve_pg_target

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
# Server text is printed only if it looks like a stable code (`sec` PR 16a L3).
_CODE: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Smart CDN (supabase.com/docs/guides/storage/cdn/fundamentals): the CDN served its own copy.
# REVALIDATED and UPDATING also count as hits in the docs' metrics, but they involve the
# origin approving the request, so they are no proof of a cached copy here (`sec` M1).
CACHE_HIT_STATUSES: Final = frozenset({"HIT", "STALE"})
_CACHE_STATUS: Final = re.compile(r"[A-Z]{1,16}")
REGISTER_SQL: Final = (
    "select r.document_id, r.status from private.register_document($1, $2, $3, $4, $5, $6) r"
)


Status = Literal["PASS", "FAIL", "NOT PROVEN", "CACHED"]


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    status: Status
    detail: str

    @property
    def ok(self) -> bool:
        """Does not fail the run: PASS, or CACHED (proven served from the CDN cache)."""
        return self.status in ("PASS", "CACHED")

    def line(self) -> str:
        return f"{self.status} {self.name:<44} {self.detail}"


@dataclass(frozen=True, slots=True)
class Member:
    token: str = field(repr=False)
    org_id: UUID

    def headers(self, key: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "apikey": key}


DbTarget = Target


def _code(value: object) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else "-"


def storage_status(response: httpx.Response) -> int:
    """storage-api wraps errors in a 400 with the real status in the body's `statusCode`."""
    if response.status_code != 400:
        return response.status_code
    try:
        return int(json_body(response)["statusCode"])
    except (KeyError, TypeError, ValueError):
        return 400


def refused(response: httpx.Response) -> bool:
    # A 3xx is not a refusal: redirects aren't followed, so where it points is unknown.
    return response.status_code >= 400


def cache_status(response: httpx.Response) -> str | None:
    """The CDN's `cf-cache-status`, only if it is a plain upper-case token."""
    value = response.headers.get("cf-cache-status", "")
    return value if _CACHE_STATUS.fullmatch(value) else None


def detail_of(response: httpx.Response) -> str:
    status = cache_status(response)
    return f"HTTP {storage_status(response)}" + (f" cf-cache-status={status}" if status else "")


def cache_nonce() -> dict[str, str]:
    """A fresh query string, as the API's read-back: storage-api authorizes the request
    again. It doesn't keep the bytes out of the cache (ADR 0013 "16b fix")."""
    return {"cacheNonce": secrets.token_hex(16)}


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
    return resolve_pg_target(url, "po_api", confirmed, ca_file)


async def register_pending(target: DbTarget, member: Member, data: bytes) -> UUID:
    """`private.register_document` as `authenticated` with the member's own claims."""
    claims = {k: v for k, v in token_claims(member.token).items() if k in RLS_CLAIMS}
    conn = await connect_target(target)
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

    def record(self, name: str, ok: bool, detail: str, *, proven: bool = True) -> bool:
        """PASS or FAIL; a would-be PASS whose control failed (`proven`) is NOT PROVEN."""
        status: Status = "FAIL" if not ok else "PASS" if proven else "NOT PROVEN"
        return self._add(Check(name, status, detail))

    def _add(self, check: Check) -> bool:
        self.results.append(check)
        print(check.line(), flush=True)
        return check.status == "PASS"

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

    def read_refused(
        self, name: str, response: httpx.Response, *, proven: bool, cache_excuses: bool
    ) -> None:
        """A refused read passes. A 200 is CACHED only if `cache_excuses`, the control held
        (`proven`) and the CDN says it served its own copy (HIT or STALE; ADR 0013 residual
        risk). Anything else answering 200 is a FAIL: REVALIDATED or UPDATING would mean
        storage-api itself approved the read."""
        status = cache_status(response)
        if not refused(response) and cache_excuses and proven and status in CACHE_HIT_STATUSES:
            detail = f"HTTP 200 served from the CDN cache (cf-cache-status={status})"
            self._add(Check(name, "CACHED", detail))
            return
        self.record(name, refused(response), detail_of(response), proven=proven)

    def reads_refused(
        self,
        member: Member,
        label: str,
        bucket: str,
        path: str,
        *,
        proven: bool = True,
        cache_excuses: bool = False,
    ) -> None:
        """Read, info, sign, list and public URL: every one refused or empty for `member`.

        With `cache_excuses` (the uploader after confirm), the plain read and the plain info
        may be CACHED with the CDN's proof; the same two with a fresh nonce must be refused,
        whatever the CDN says (a 200 there would mean the nonce no longer makes storage-api
        authorize the read again: FAIL)."""
        get_url = f"/storage/v1/object/authenticated/{bucket}/{path}"
        info_url = f"/storage/v1/object/info/authenticated/{bucket}/{path}"
        get = self.call(member, "GET", get_url)
        self.read_refused(f"{label}: read refused", get, proven=proven, cache_excuses=cache_excuses)
        if cache_excuses:
            fresh = self.call(member, "GET", get_url, params=cache_nonce())
            self.record(
                f"{label}: read refused (fresh nonce)",
                refused(fresh),
                detail_of(fresh),
                proven=proven,
            )
        info = self.call(member, "GET", info_url)
        self.read_refused(
            f"{label}: info refused", info, proven=proven, cache_excuses=cache_excuses
        )
        if cache_excuses:
            fresh_info = self.call(member, "GET", info_url, params=cache_nonce())
            self.record(
                f"{label}: info refused (fresh nonce)",
                refused(fresh_info),
                detail_of(fresh_info),
                proven=proven,
            )
        sign = self.call(
            member, "POST", f"/storage/v1/object/sign/{bucket}/{path}", json={"expiresIn": 60}
        )
        self.record(f"{label}: sign refused", refused(sign), detail_of(sign), proven=proven)
        prefix, name = path.rsplit("/", 1)
        listed = self.call(
            member, "POST", f"/storage/v1/object/list/{bucket}", json={"prefix": prefix + "/"}
        )
        hidden = refused(listed) or name not in listed.text
        self.record(f"{label}: list shows nothing", hidden, detail_of(listed), proven=proven)
        public = self.call(member, "GET", f"/storage/v1/object/public/{bucket}/{path}")
        self.record(
            f"{label}: public URL refused", refused(public), detail_of(public), proven=proven
        )

    def storage_checks(
        self,
        uploader: Member,
        outsider: Member,
        db: DbTarget,
        data: bytes,
        *,
        renewed: Member | None = None,
    ) -> None:
        """`renewed`: a second session of the uploader, used only after the confirm."""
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

        # 16b: hosted, the CDN asks storage-api for the info first, then serves the object;
        # the two are separate lines, so the Storage logs show which one a failure was.
        info = self.call(
            uploader,
            "GET",
            f"/storage/v1/object/info/authenticated/{BUCKET}/{path}",
            params=cache_nonce(),
        )
        info_ok = info.status_code == 200 and json_body(info).get("size") == len(data)
        self.record("drift: own pending info (the CDN's first request)", info_ok, detail_of(info))
        own = self.call(
            uploader,
            "GET",
            f"/storage/v1/object/authenticated/{BUCKET}/{path}",
            params=cache_nonce(),
        )
        same = own.status_code == 200 and own.content == data
        self.record("drift: own pending object reads back (fresh nonce)", same, detail_of(own))
        # ADR 0013's residual scenario, made on purpose: a plain read (no nonce) while
        # pending, which the CDN may serve and cache for this uploader (hosted, the nonce
        # read above already left a copy it hits). Only because of it may a plain read after
        # confirm be CACHED; a nonce read after confirm never is.
        plain = self.call(uploader, "GET", f"/storage/v1/object/authenticated/{BUCKET}/{path}")
        plain_ok = plain.status_code == 200 and plain.content == data
        self.record(
            "drift: own pending plain read (may seed the cache)", plain_ok, detail_of(plain)
        )
        # The control of every refusal below: the same reads work for their owner.
        proven = info_ok and same and plain_ok
        sign = self.call(
            uploader, "POST", f"/storage/v1/object/sign/{BUCKET}/{path}", json={"expiresIn": 60}
        )
        self.record(
            "drift: own pending object can't be signed",
            refused(sign),
            detail_of(sign),
            proven=proven,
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
        self.reads_refused(outsider, "R9 outsider, pending object", BUCKET, path, proven=proven)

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
        if not ok:
            detail += f" {_code(body.get('detail'))}"
        self.record("drift: the API resume confirms the upload", ok, detail)

        # Only a confirmed object proves the "no longer pending" refusals.
        confirmed = proven and ok
        self.reads_refused(
            uploader,
            "R9 uploader, confirmed object",
            BUCKET,
            path,
            proven=confirmed,
            cache_excuses=True,
        )
        if renewed is not None:
            # A token the CDN has never seen. CACHED here would mean its cache is per user,
            # not per JWT, so the residual window isn't bounded by the JWT's expiry.
            again = self.call(renewed, "GET", f"/storage/v1/object/authenticated/{BUCKET}/{path}")
            self.read_refused(
                "R9 uploader (new session), confirmed object: read refused",
                again,
                proven=confirmed,
                cache_excuses=True,
            )
        self.reads_refused(
            outsider, "R9 outsider, confirmed object", BUCKET, path, proven=confirmed
        )
        for org in (outsider.org_id, uploader.org_id):
            seen = self.api_call(outsider, "GET", f"/documents/{document_id}", org)
            which = "own" if org == outsider.org_id else "other"
            self.record(
                f"R9: API hides the document (X-Org-Id {which})",
                seen.status_code in (403, 404),
                f"HTTP {seen.status_code}",
                proven=confirmed,
            )

    def parses_checks(self, uploader: Member, outsider: Member, document_id: UUID) -> None:
        path = f"{uploader.org_id}/{document_id}/parse.v1.json"
        state = self.api_call(uploader, "GET", f"/documents/{document_id}", uploader.org_id)
        status = json_body(state).get("status")
        if not self.record(
            "parses: the document exists and was extracted",
            state.status_code == 200 and status in ("extracted", "failed"),
            f"HTTP {state.status_code} {_code(status)}",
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
                if label == "uploader":
                    # A second session, unused until after the confirm (ADR 0013: is the CDN
                    # cache per JWT or per user?). The password is not kept for later.
                    members.append(Member(sign_in(auth, key, email.strip(), password), org))
                del password
        uploader, renewed, outsider = members
        if token_claims(uploader.token).get("sub") == token_claims(outsider.token).get("sub"):
            raise ToolError("Uploader and outsider must be two different users.")
        with client(supabase_url, transport) as storage, client(api_url, transport) as api:
            checker = Checker(storage, api, key, register)
            if db is None and parses_document is not None:
                checker.parses_checks(uploader, outsider, parses_document)
            elif db is not None:
                checker.storage_checks(uploader, outsider, db, data, renewed=renewed)
    except ToolError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # fixed text only (`sec` PR 16a L5): never the details
        print(f"error: unexpected failure ({type(error).__name__}).", file=sys.stderr)
        return 1
    counts = dict.fromkeys(("PASS", "CACHED", "NOT PROVEN", "FAIL"), 0)
    for check in checker.results:
        counts[check.status] += 1
    print(
        f"Result: {counts['PASS']}/{len(checker.results)} passed"
        + (f", {counts['CACHED']} CACHED (ADR 0013 residual risk)" if counts["CACHED"] else "")
        + (f", {counts['NOT PROVEN']} NOT PROVEN" if counts["NOT PROVEN"] else "")
        + (f", {counts['FAIL']} FAILED" if counts["FAIL"] else "")
    )
    return 0 if all(check.ok for check in checker.results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
