"""tools/hosted_storage_check.py offline (M1 PR 16a T8): the database target guard, the
token handling, and the verdicts over httpx.MockTransport. The local positive control is
test_hosted_storage_check_integration.py."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest

from tools import hosted_storage_check as tool
from tools._operator import ToolError

PASSWORD = "CanaryPassw0rdNeverShown"
POOLER = "aws-0-us-east-1.pooler.supabase.com"
DEV_PO_API = f"postgresql://po_api.ynscpsuhflxyklsfhdei:{PASSWORD}@{POOLER}:5432/postgres"
LOCAL_PO_API = f"postgresql://po_api:{PASSWORD}@127.0.0.1:54322/postgres"
UP_ORG = UUID("5d1e5a8e-1a2b-4c3d-8e9f-0a1b2c3d4e5f")
OUT_ORG = UUID("6e2f6b9f-2b3c-4d4e-9f0a-1b2c3d4e5f60")
DOC = UUID("0b8f4f4e-7f1c-4d55-9f43-3c1d1c2a9e10")
API = "https://api-dev.example.com"
SUPABASE = "https://ynscpsuhflxyklsfhdei.supabase.co"


def jwt(claims: dict[str, Any]) -> str:
    def part(value: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part(claims)}.c2lnbmF0dXJl"


UP_TOKEN = jwt(
    {
        "sub": "11111111-1111-4111-8111-111111111111",
        "role": "authenticated",
        "user_metadata": {"x": "never sent"},
        "aud": "authenticated",
    }
)
OUT_TOKEN = jwt({"sub": "22222222-2222-4222-8222-222222222222", "role": "authenticated"})
UPLOAD_TOKEN = jwt({"exp": 1_000_7200, "iat": 1_000_0000, "url": "documents/x"})


@pytest.fixture
def ca_file() -> str:
    import certifi

    return certifi.where()


# --- the database target ------------------------------------------------------------------


def test_dev_po_api_is_accepted_with_confirmation_and_ca(ca_file: str) -> None:
    target = tool.resolve_db_target(DEV_PO_API, {POOLER}, ca_file)
    assert target.host == POOLER and target.ssl_context is not None
    assert PASSWORD not in repr(target)


def test_local_needs_nothing_else() -> None:
    target = tool.resolve_db_target(LOCAL_PO_API, set(), None)
    assert target.host == "127.0.0.1" and target.ssl_context is None


@pytest.mark.parametrize(
    ("url", "message"),
    [
        (DEV_PO_API.replace("ynscpsuhflxyklsfhdei", "abcdefghijklmnopqrst"), "Only the dev"),
        (DEV_PO_API.replace(POOLER, "db.example.com"), "Only the dev"),
        (DEV_PO_API.replace("po_api.", "postgres."), "`po_api` connection string"),
        (DEV_PO_API.replace("po_api.", "po_worker."), "`po_api` connection string"),
        (DEV_PO_API + "?sslmode=disable", "sslmode=disable"),
        (f"postgresql://po_api.ynscpsuhflxyklsfhdei@{POOLER}:5432/postgres", "no password"),
        (f"https://x:{PASSWORD}@example.com", "postgresql://"),
    ],
)
def test_refused_database_targets_never_echo_the_string(
    url: str, message: str, ca_file: str
) -> None:
    with pytest.raises(ToolError, match=message) as caught:
        tool.resolve_db_target(url, {POOLER, "db.example.com"}, ca_file)
    assert PASSWORD not in str(caught.value) and url not in str(caught.value)


def test_dev_without_confirmation_or_ca_is_refused(ca_file: str) -> None:
    with pytest.raises(ToolError, match="--confirm-host"):
        tool.resolve_db_target(DEV_PO_API, set(), ca_file)
    with pytest.raises(ToolError, match="--ca-file"):
        tool.resolve_db_target(DEV_PO_API, {POOLER}, None)


def test_token_claims_reads_the_payload_and_refuses_garbage() -> None:
    assert tool.token_claims(OUT_TOKEN)["sub"].startswith("2222")
    for bad in ("", "one.part", "a.!!!.c", jwt({}).replace(".", "", 1)):
        with pytest.raises(ToolError):
            tool.token_claims(bad)


# --- the verdicts -------------------------------------------------------------------------


class World:
    """Answers like a correct hosted project unless a route is overridden."""

    def __init__(self, overrides: dict[str, Callable[[httpx.Request], httpx.Response]]) -> None:
        self.overrides = overrides
        self.requests: list[httpx.Request] = []
        self.data = tool.FIXTURE.read_bytes()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path, method = request.url.path, request.method
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        who = "up" if token == UP_TOKEN else "out" if token == OUT_TOKEN else "none"
        for key, handler in self.overrides.items():
            if key in f"{method} {path} {who}":
                return handler(request)
        refused = httpx.Response(400, json={"statusCode": "403", "error": "Unauthorized"})
        if path == "/auth/v1/token":
            body = json.loads(request.content)
            token_for = UP_TOKEN if body["email"].startswith("up") else OUT_TOKEN
            return httpx.Response(200, json={"access_token": token_for})
        if path.startswith("/storage/v1/object/upload/sign/"):
            name = path.split("/upload/sign/", 1)[1]
            return httpx.Response(
                200, json={"url": f"/object/upload/sign/{name}?token={UPLOAD_TOKEN}"}
            )
        if method == "PUT" and "/object/upload/sign/" in path:
            return httpx.Response(200, json={"Key": "x"})
        if method == "GET" and "/object/authenticated/documents/" in path and who == "up":
            pending = not any(
                r.method == "POST" and r.url.path == "/documents" for r in self.requests
            )
            return httpx.Response(200, content=self.data) if pending else refused
        if path.startswith("/storage/v1/object/list/"):
            return httpx.Response(200, json=[])
        if path.startswith("/storage/v1/"):
            return refused
        if method == "POST" and path == "/documents":
            return httpx.Response(201, json={"id": str(DOC), "status": "received"})
        if method == "GET" and path == f"/documents/{DOC}":
            if who == "up":
                return httpx.Response(200, json={"id": str(DOC), "status": "extracted"})
            return httpx.Response(404, json={"detail": "document_not_found"})
        return httpx.Response(404)


def run(
    world: World,
    *extra: str,
    register: Callable[..., UUID] | None = None,
) -> tuple[int, list[tuple[str, Any]]]:
    seen: list[tuple[str, Any]] = []

    def fake_register(target: Any, member: Any, data: bytes) -> UUID:
        seen.append((target.host, member))
        return DOC

    code = tool.main(
        [
            "--api-url",
            API,
            "--supabase-url",
            SUPABASE,
            "--publishable-key",
            "sb_publishable_x",
            "--uploader-email",
            "up@example.com",
            "--uploader-org",
            str(UP_ORG),
            "--outsider-email",
            "out@example.com",
            "--outsider-org",
            str(OUT_ORG),
            "--confirm-host",
            "api-dev.example.com",
            "--confirm-host",
            "ynscpsuhflxyklsfhdei.supabase.co",
            *extra,
        ],
        prompt_secret=lambda p: LOCAL_PO_API if "po_api" in p else PASSWORD,
        transport=httpx.MockTransport(world),
        register=register or fake_register,
    )
    return code, seen


def test_a_correct_project_passes_every_check(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    code, seen = run(World({}))
    out, err = capsys.readouterr()
    assert code == 0, out + err
    assert "FAIL" not in out
    assert "exp - iat = 7200 s" in out
    assert seen[0][1].token == UP_TOKEN and seen[0][1].org_id == UP_ORG
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for text in (out, err, logged):
        for canary in (PASSWORD, UP_TOKEN, OUT_TOKEN, UPLOAD_TOKEN, "up@example.com"):
            assert canary not in text


def _ok(http_status: int = 200, **body: Any) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _r: httpx.Response(http_status, json=body or {"ok": True})


@pytest.mark.parametrize(
    ("route", "handler", "failed_check"),
    [
        ("POST /storage/v1/object/documents/" + str(UP_ORG), _ok(), "R9: outsider can't write"),
        ("POST /storage/v1/object/documents/" + str(OUT_ORG), _ok(), "R9: uploader can't write"),
        ("/object/sign/documents/", _ok(signedURL="/x"), "sign"),
        ("GET /storage/v1/object/public/", _ok(), "public URL refused"),
        ("POST /documents up", _ok(409, detail="upload_incomplete"), "drift: the API resume"),
        ("POST /documents up", _ok(201, id=str(uuid4()), status="received"), "drift: the API"),
        ("POST /documents up", _ok(201, id=str(DOC), status="awaiting_upload"), "drift: the API"),
        ("GET /documents/" + str(DOC) + " out", _ok(200, id=str(DOC)), "R9: API hides"),
    ],
)
def test_each_broken_rule_fails_its_check(
    route: str,
    handler: Callable[[httpx.Request], httpx.Response],
    failed_check: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, _ = run(World({route: handler}))
    out = capsys.readouterr().out
    assert code == 1
    assert any(line.startswith("FAIL") and failed_check in line for line in out.splitlines())


def test_a_list_that_shows_the_object_fails(capsys: pytest.CaptureFixture[str]) -> None:
    world = World(
        {
            "POST /storage/v1/object/list/documents out": lambda _r: httpx.Response(
                200, json=[{"name": "original"}]
            )
        }
    )
    assert run(world)[0] == 1
    assert "FAIL R9 outsider, pending object: list shows nothing" in capsys.readouterr().out


def test_another_lifetime_fails_and_prints_only_the_number(
    capsys: pytest.CaptureFixture[str],
) -> None:
    short = jwt({"exp": 3600, "iat": 0})
    world = World(
        {
            "/upload/sign/": lambda r: (
                httpx.Response(200, json={"url": f"/object/upload/sign/x?token={short}"})
                if r.method == "POST"
                else httpx.Response(200)
            )
        }
    )
    assert run(world)[0] == 1
    out = capsys.readouterr().out
    assert "FAIL signed upload lifetime is 7200 s" in out and "exp - iat = 3600 s" in out
    assert short not in out


def test_a_pending_object_that_does_not_read_back_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = World(
        {
            "GET /storage/v1/object/authenticated/documents/": lambda r: httpx.Response(
                200, content=b"other bytes"
            )
        }
    )
    assert run(world)[0] == 1
    assert "FAIL drift: own pending object reads back" in capsys.readouterr().out


def test_no_signed_url_stops_the_run(capsys: pytest.CaptureFixture[str]) -> None:
    world = World({"POST /storage/v1/object/upload/sign/": _ok(400, statusCode="403")})
    assert run(world)[0] == 1
    assert "Can't continue without a signed upload URL" in capsys.readouterr().err


def test_parses_mode_skips_the_database_and_checks_the_parse_path(
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = World({})
    code, seen = run(world, "--parses-document", str(DOC))
    out = capsys.readouterr().out
    assert code == 0, out
    assert seen == []  # no database step, no po_api prompt
    paths = {r.url.path for r in world.requests}
    assert f"/storage/v1/object/authenticated/parses/{UP_ORG}/{DOC}/parse.v1.json" in paths


def test_parses_write_refused_only_by_the_type_filter_fails(
    capsys: pytest.CaptureFixture[str],
) -> None:
    world = World({"POST /storage/v1/object/parses/": _ok(400, statusCode="415")})
    assert run(world, "--parses-document", str(DOC))[0] == 1
    assert "FAIL parses: a member can't write" in capsys.readouterr().out


def test_same_user_twice_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    world = World(
        {"/auth/v1/token": lambda _r: httpx.Response(200, json={"access_token": UP_TOKEN})}
    )
    assert run(world)[0] == 1
    assert "two different users" in capsys.readouterr().err


@pytest.mark.parametrize(
    "extra",
    [
        ["--uploader-org", str(OUT_ORG)],
        ["--uploader-org", "nope"],
        ["--publishable-key", "sb_secret_canary"],
    ],
)
def test_bad_arguments_send_nothing(extra: list[str]) -> None:
    world = World({})
    assert run(world, *extra)[0] == 1
    assert world.requests == []


def test_the_register_step_uses_only_rls_claims(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []

    class Conn:
        async def execute(self, _sql: str, claims: str) -> None:
            sent.append(claims)

        async def fetchrow(self, *_a: Any) -> dict[str, Any]:
            return {"document_id": DOC, "status": "awaiting_upload"}

        def transaction(self) -> Any:
            @asynccontextmanager
            async def tx() -> Any:
                yield

            return tx()

        async def close(self) -> None:
            pass

    async def connect(*_a: Any, **_k: Any) -> Conn:
        return Conn()

    monkeypatch.setattr(asyncpg, "connect", connect)
    target = tool.resolve_db_target(LOCAL_PO_API, set(), None)
    member = tool.Member(UP_TOKEN, UP_ORG)
    assert asyncio.run(tool.register_pending(target, member, b"x")) == DOC
    claims = json.loads(sent[0])
    assert claims["sub"].startswith("1111") and "user_metadata" not in claims


def _patch_connect(monkeypatch: pytest.MonkeyPatch, fetchrow: Callable[[], Any]) -> None:
    class Conn:
        async def execute(self, *_a: Any) -> None:
            pass

        async def fetchrow(self, *_a: Any) -> Any:
            return fetchrow()

        def transaction(self) -> Any:
            @asynccontextmanager
            async def tx() -> Any:
                yield

            return tx()

        async def close(self) -> None:
            pass

    async def connect(*_a: Any, **_k: Any) -> Conn:
        return Conn()

    monkeypatch.setattr(asyncpg, "connect", connect)


def _register_local() -> UUID:
    target = tool.resolve_db_target(LOCAL_PO_API, set(), None)
    return asyncio.run(tool.register_pending(target, tool.Member(UP_TOKEN, UP_ORG), b"x"))


@pytest.mark.parametrize("status", ["received", "extracted", "failed"])
def test_a_document_that_is_not_pending_stops_the_run(
    status: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # register_document returns the org's existing document for the same file: not pending.
    _patch_connect(monkeypatch, lambda: {"document_id": DOC, "status": status})
    with pytest.raises(ToolError, match="isn't pending"):
        _register_local()


def test_a_register_error_is_reported_by_sqlstate_only(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Any:
        error = asyncpg.PostgresError(f"detail with {PASSWORD} {LOCAL_PO_API}")
        error.sqlstate = "P0429"
        raise error

    _patch_connect(monkeypatch, boom)
    with pytest.raises(ToolError) as caught:
        _register_local()
    assert str(caught.value) == "register_document failed (P0429)."


def test_member_repr_hides_the_token() -> None:
    assert UP_TOKEN not in repr(tool.Member(UP_TOKEN, UP_ORG))


# --- `sec` PR 16a: the po_api string goes through the same strict parse --------------------


@pytest.mark.parametrize(
    "url",
    [
        f"postgresql://po_api:{PASSWORD}@db.abcdefghijklmnopqrst.supabase.co,x@127.0.0.1:54322/postgres",
        f"postgresql://po_api:{PASSWORD}@db.abcdefghijklmnopqrst.supabase.co:5432,x@localhost:54322/postgres",
        LOCAL_PO_API + "?service=prod",
        f"postgresql://po_api:Canary{chr(0xFF20)}x@127.0.0.1:54322/postgres",
    ],
)
def test_a_string_that_parses_two_ways_is_refused(url: str, ca_file: str) -> None:
    with pytest.raises(ToolError) as caught:
        tool.resolve_db_target(url, {POOLER, "127.0.0.1"}, ca_file)
    assert PASSWORD not in str(caught.value) and "Canary" not in str(caught.value)


def test_a_redirect_is_not_a_refusal(capsys: pytest.CaptureFixture[str]) -> None:
    world = World(
        {
            "GET /storage/v1/object/public/": lambda _r: httpx.Response(
                302, headers={"location": "https://elsewhere.example.com/x"}
            )
        }
    )
    assert run(world)[0] == 1
    assert "FAIL R9 outsider, pending object: public URL refused" in capsys.readouterr().out


def test_free_text_from_the_api_is_never_printed(capsys: pytest.CaptureFixture[str]) -> None:
    world = World({"POST /documents up": _ok(409, detail="Acme Corp PO 4411 \x1b[2J")})
    assert run(world)[0] == 1
    out = capsys.readouterr().out
    assert "Acme" not in out and "\x1b" not in out
    assert "FAIL drift: the API resume confirms the upload" in out
