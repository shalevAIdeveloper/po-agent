"""tools/deployed_smoke.py offline: Auth and the API over httpx.MockTransport, a fake clock
(M1 PR 16a T7). Nothing here reaches a network; the real tool is owner-only (16b)."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.extraction.inputs.limits import UPLOAD_MIME_BY_KIND
from tools import deployed_smoke as tool
from tools._operator import ToolError

PASSWORD = "CanaryPassw0rdNeverShown"
TOKEN = "eyJcanary.access-token.never-shown"
EMAIL = "canary.member@example.com"
ORG = "5d1e5a8e-1a2b-4c3d-8e9f-0a1b2c3d4e5f"
API = "https://api-dev.example.com"
SUPABASE = "https://ynscpsuhflxyklsfhdei.supabase.co"
VALID_PARSED = json.loads(
    (tool.FIXTURES_DIR / "pdf_grid_basic" / "expected.json").read_text(encoding="utf-8")
)
SECRET_VALUE = VALID_PARSED["header"]["customer_po_number"]


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class FakeApi:
    """Every upload gets a new document; `script(case)` gives its statuses over the polls."""

    def __init__(
        self,
        statuses: Callable[[str], Sequence[tuple[str, str | None]]] | None = None,
        upload_status: int = 201,
        extraction: Callable[[str], httpx.Response] | None = None,
        clock: Clock | None = None,
        upload_seconds: float = 0.0,
    ) -> None:
        self.statuses = statuses or (lambda _f: [("received", None), ("extracted", None)])
        self.upload_status = upload_status
        self.extraction = extraction or (
            lambda _d: httpx.Response(
                200,
                json={
                    "status": "succeeded",
                    "schema_version": "po_extraction.v1",
                    "parsed": VALID_PARSED,
                },
            )
        )
        self.clock = clock
        self.upload_seconds = upload_seconds
        self.requests: list[httpx.Request] = []
        self.docs: dict[str, list[tuple[str, str | None]]] = {}
        self.active = 0
        self.max_active = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/auth/v1/token":
            return httpx.Response(200, json={"access_token": TOKEN})
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["x-org-id"] == ORG
        if request.method == "POST" and path == "/documents":
            filename = _filename(request)
            document_id = str(uuid4())
            self.docs[document_id] = list(self.statuses(filename))
            self.active = sum(
                1 for s in self.docs.values() if s and s[0][0] not in tool.FINAL_STATUSES
            )
            self.max_active = max(self.max_active, self.active)
            if self.clock is not None:
                self.clock.now += self.upload_seconds
            body = {
                "id": document_id,
                "status": "received",
                "duplicate": self.upload_status == 200,
                "original_filename": f"secret-name-{SECRET_VALUE}.pdf",
            }
            if self.upload_status >= 400:
                return httpx.Response(self.upload_status, json={"detail": "daily_limit_reached"})
            return httpx.Response(self.upload_status, json=body)
        parts = path.strip("/").split("/")
        if parts[:1] == ["documents"] and len(parts) == 3 and parts[2] == "extraction":
            return self.extraction(parts[1])
        if parts[:1] == ["documents"] and len(parts) == 2:
            script = self.docs[parts[1]]
            status, code = script.pop(0) if len(script) > 1 else script[0]
            return httpx.Response(
                200,
                json={
                    "id": parts[1],
                    "status": status,
                    "error_code": code,
                    "original_filename": f"x-{SECRET_VALUE}.pdf",
                },
            )
        return httpx.Response(404, json={"detail": "not_found"})


def _recording(seen: list[Any]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(500)

    return httpx.MockTransport(handle)


def _filename(request: httpx.Request) -> str:
    content = request.content.decode("latin-1")
    return content.split('filename="', 1)[1].split('"', 1)[0]


def argv(*extra: str) -> list[str]:
    return [
        "--api-url",
        API,
        "--supabase-url",
        SUPABASE,
        "--publishable-key",
        "sb_publishable_x",
        "--email",
        EMAIL,
        "--org",
        ORG,
        "--confirm-host",
        "api-dev.example.com",
        "--confirm-host",
        "ynscpsuhflxyklsfhdei.supabase.co",
        *extra,
    ]


def run(api: FakeApi, *extra: str, answer: str = "y", clock: Clock | None = None) -> int:
    clock = clock or api.clock or Clock()
    return tool.main(
        argv(*extra),
        prompt_secret=lambda _p: PASSWORD,
        ask=lambda _p: answer,
        transport=httpx.MockTransport(api),
        clock=clock,
        sleep=clock.sleep,
    )


def _no_secrets(capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture) -> str:
    out, err = capsys.readouterr()
    logged = "\n".join(r.getMessage() for r in caplog.records)
    for text in (out, err, logged):
        for canary in (PASSWORD, TOKEN, EMAIL, SECRET_VALUE, "secret-name-"):
            assert canary not in text, canary
    return out + err


# --- fixtures -----------------------------------------------------------------------------


def test_the_six_committed_fixtures_load_and_detect_as_their_type() -> None:
    fixtures = tool.load_fixtures()
    assert [f.kind for f in fixtures] == ["pdf", "png", "jpeg", "xlsx", "csv", "eml"]
    assert all(f.data for f in fixtures)


def test_a_missing_fixture_stops_before_any_request(tmp_path: Path) -> None:
    with pytest.raises(ToolError, match="missing"):
        tool.load_fixtures(tmp_path)


def test_a_fixture_that_is_not_synthetic_is_refused(tmp_path: Path) -> None:
    _kind, case, filename = tool.CASES[0]
    (tmp_path / case).mkdir()
    (tmp_path / case / filename).write_bytes((tool.FIXTURES_DIR / case / filename).read_bytes())
    (tmp_path / case / "meta.json").write_text('{"synthetic": false}')
    with pytest.raises(ToolError, match="not marked synthetic"):
        tool.load_fixtures(tmp_path)


def test_a_fixture_of_the_wrong_type_is_refused(tmp_path: Path) -> None:
    _kind, case, filename = tool.CASES[0]
    (tmp_path / case).mkdir()
    png = tool.FIXTURES_DIR / tool.CASES[1][1] / tool.CASES[1][2]
    (tmp_path / case / filename).write_bytes(png.read_bytes())
    (tmp_path / case / "meta.json").write_text('{"synthetic": true}')
    with pytest.raises(ToolError, match="expected pdf"):
        tool.load_fixtures(tmp_path)


# --- the happy path and the rules ---------------------------------------------------------


def test_all_six_pass_one_at_a_time(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeApi()
    assert run(api) == 0
    text = _no_secrets(capsys, caplog)
    assert "Result: 6/6 passed" in text
    assert text.count("PASS ") == 6 and "schema: valid" in text
    assert api.max_active == 1  # never a second upload while one is in flight
    uploads = [r for r in api.requests if r.method == "POST" and r.url.path == "/documents"]
    assert [_filename(r) for r in uploads] == [c[2] for c in tool.CASES]
    mimes = [
        r.content.decode("latin-1").split("Content-Type: ", 1)[1].split("\r\n", 1)[0]
        for r in uploads
    ]
    assert mimes == [UPLOAD_MIME_BY_KIND[c[0]] for c in tool.CASES]


def test_uploads_wait_for_each_final_status_before_the_next() -> None:
    order: list[str] = []
    api = FakeApi(statuses=lambda _f: [("received", None)] * 3 + [("extracted", None)])
    inner = api.__call__

    def spy(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/auth/v1/token":
            order.append("upload" if request.method == "POST" else "get")
        return inner(request)

    clock = Clock()
    tool.main(
        argv(),
        prompt_secret=lambda _p: PASSWORD,
        ask=lambda _p: "y",
        transport=httpx.MockTransport(spy),
        clock=clock,
        sleep=clock.sleep,
    )
    # Each upload is followed by its polls and the extraction read before the next upload.
    first_two = [i for i, kind in enumerate(order) if kind == "upload"][:2]
    assert order[first_two[0] + 1 : first_two[1]].count("get") >= 4


def test_not_final_within_120_seconds_fails(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeApi(
        statuses=lambda f: [("extracting", None)] if f.endswith(".pdf") else [("extracted", None)]
    )
    assert run(api) == 1
    text = _no_secrets(capsys, caplog)
    assert "not final within 120s" in text and "1 FAILED" in text


def test_the_deadline_counts_from_the_upload_answer() -> None:
    clock = Clock()
    # Final after 117 s of polling: passes even though the upload itself took 30 s.
    api = FakeApi(
        statuses=lambda _f: [("received", None)] * 39 + [("extracted", None)],
        clock=clock,
        upload_seconds=30.0,
    )
    assert run(api, clock=clock) == 0


def test_one_poll_past_the_deadline_fails() -> None:
    api = FakeApi(statuses=lambda _f: [("received", None)] * 41 + [("extracted", None)])
    assert run(api) == 1


def test_spend_limit_is_named_on_a_timeout(capsys: pytest.CaptureFixture[str]) -> None:
    api = FakeApi(
        statuses=lambda _f: [("extracting", None)],
        extraction=lambda _d: httpx.Response(200, json={"error_code": "spend_limit_reached"}),
    )
    assert run(api) == 1
    assert "spend_limit_reached" in capsys.readouterr().out


def test_failed_with_a_known_code_passes_with_a_warn(capsys: pytest.CaptureFixture[str]) -> None:
    api = FakeApi(
        statuses=lambda f: (
            [("failed", "too_many_pages")] if f.endswith(".png") else [("extracted", None)]
        )
    )
    assert run(api) == 0
    out = capsys.readouterr().out
    assert "WARN png" in out and "1 with a WARN" in out


def test_failed_with_an_unknown_code_fails(capsys: pytest.CaptureFixture[str]) -> None:
    api = FakeApi(
        statuses=lambda f: (
            [("failed", "made_up_code")] if f.endswith(".csv") else [("extracted", None)]
        )
    )
    assert run(api) == 1
    assert "failed with an unknown code" in capsys.readouterr().out


def test_a_code_that_is_not_a_stable_code_is_never_printed(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    # A status or error code is printed only if it looks like a code (`_CODE`): free text
    # from the API could carry document data.
    api = FakeApi(
        statuses=lambda f: (
            [("failed", f"Bad {SECRET_VALUE}")] if f.endswith(".csv") else [("extracted", None)]
        )
    )
    assert run(api) == 1
    text = _no_secrets(capsys, caplog)
    assert "failed with an unknown code" in text


@pytest.mark.parametrize(
    "extraction",
    [
        httpx.Response(
            200,
            json={
                "status": "succeeded",
                "schema_version": "po_extraction.v1",
                "parsed": {**VALID_PARSED, "extra": 1},
            },
        ),
        httpx.Response(
            200,
            json={
                "status": "succeeded",
                "schema_version": "po_extraction.v2",
                "parsed": VALID_PARSED,
            },
        ),
        httpx.Response(
            200,
            json={"status": "failed", "schema_version": "po_extraction.v1", "parsed": VALID_PARSED},
        ),
        httpx.Response(
            200, json={"status": "succeeded", "schema_version": "po_extraction.v1", "parsed": None}
        ),
        httpx.Response(404, json={"detail": "extraction_not_found"}),
    ],
)
def test_an_invalid_extraction_fails(extraction: httpx.Response) -> None:
    api = FakeApi(extraction=lambda _d: extraction)
    assert run(api) == 1


def test_a_duplicate_fails_by_default(capsys: pytest.CaptureFixture[str]) -> None:
    api = FakeApi(upload_status=200)
    assert run(api) == 1
    out = capsys.readouterr().out
    assert "use a fresh org" in out
    assert not any(r.method == "GET" and r.url.path.startswith("/documents/") for r in api.requests)


def test_allow_duplicates_reports_not_timed(capsys: pytest.CaptureFixture[str]) -> None:
    api = FakeApi(upload_status=200)
    assert run(api, "--allow-duplicates") == 0
    assert capsys.readouterr().out.count("not timed") == 6


def test_an_upload_error_prints_the_status_and_code_only(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeApi(upload_status=429)
    assert run(api) == 1
    text = _no_secrets(capsys, caplog)
    assert "upload HTTP 429" in text and "daily_limit_reached" in text


def test_declining_uploads_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    api = FakeApi()
    assert run(api, answer="n") == 0
    assert [r.url.path for r in api.requests] == ["/auth/v1/token"]
    assert "Not started." in capsys.readouterr().out


# --- refusals before any request ----------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        lambda a: [x.replace(API, "http://api-dev.example.com") for x in a],
        lambda a: [x.replace("sb_publishable_x", "sb_secret_canary") for x in a],
        lambda a: ["x.example.com" if x == "api-dev.example.com" else x for x in a],
        lambda a: [x.replace(ORG, "not-a-uuid") for x in a],
    ],
)
def test_bad_arguments_send_nothing(change: Callable[[list[str]], list[str]]) -> None:
    seen: list[Any] = []
    clock = Clock()
    code = tool.main(
        change(argv()),
        prompt_secret=lambda _p: PASSWORD,
        ask=lambda _p: "y",
        transport=_recording(seen),
        clock=clock,
        sleep=clock.sleep,
    )
    assert code == 1 and seen == []


def test_supabase_host_needs_its_own_confirmation() -> None:
    args = argv()
    args = args[: args.index("ynscpsuhflxyklsfhdei.supabase.co") - 1]
    assert args[-2:] == ["--confirm-host", "api-dev.example.com"]
    seen: list[Any] = []
    code = tool.main(
        args,
        prompt_secret=lambda _p: PASSWORD,
        ask=lambda _p: "y",
        transport=_recording(seen),
    )
    assert code == 1 and seen == []


def test_not_interactive_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert tool.main(argv()) == 1
    assert "interactively" in capsys.readouterr().err


def test_the_password_has_no_argument_or_environment_variable() -> None:
    options = {a for action in tool._parser()._actions for a in action.option_strings}
    assert not any("password" in o or "token" in o for o in options)
    source = Path(tool.__file__).read_text(encoding="utf-8")
    assert "os.environ" not in source and "getenv" not in source


def test_abbreviated_flags_are_refused() -> None:
    with pytest.raises(SystemExit):
        tool.main(["--api", API])


def test_a_network_error_mid_run_reports_the_type_only(
    capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    api = FakeApi()

    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            raise httpx.ReadTimeout(f"timeout with {TOKEN}")
        return api(request)

    clock = Clock()
    code = tool.main(
        argv(),
        prompt_secret=lambda _p: PASSWORD,
        ask=lambda _p: "y",
        transport=httpx.MockTransport(handle),
        clock=clock,
        sleep=clock.sleep,
    )
    assert code == 1
    text = _no_secrets(capsys, caplog)
    assert "Request failed (ReadTimeout)" in text
