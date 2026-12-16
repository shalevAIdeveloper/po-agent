"""tools/_operator.py: target guard, key check, sign-in (M1 PR 16a T4)."""

from __future__ import annotations

import httpx
import pytest

from tools._operator import (
    ToolError,
    check_origin,
    check_publishable_key,
    client,
    describe_secret_input,
    json_body,
    sign_in,
)

PASSWORD = "CanaryPassw0rdNeverShown"
TOKEN = "eyJcanary.token.never-shown"


@pytest.mark.parametrize(
    ("url", "confirm", "expected"),
    [
        ("http://127.0.0.1:54321/", None, "http://127.0.0.1:54321"),
        ("http://localhost:8000", None, "http://localhost:8000"),
        ("https://api.example.com", "api.example.com", "https://api.example.com"),
        ("https://API.example.com/", "api.example.com", "https://API.example.com"),
    ],
)
def test_accepted_origins(url: str, confirm: str | None, expected: str) -> None:
    assert check_origin(url, confirm, "--x") == expected


@pytest.mark.parametrize(
    ("url", "confirm", "message"),
    [
        ("http://api.example.com", "api.example.com", "https"),
        ("https://api.example.com", None, "--confirm-host api.example.com"),
        ("https://api.example.com", "other.example.com", "--confirm-host api.example.com"),
        ("ftp://api.example.com", "api.example.com", "http(s) origin"),
        ("api.example.com", None, "http(s) origin"),
        ("https://user:pw@api.example.com", "api.example.com", "bare origin"),
        ("https://api.example.com/?a=1", "api.example.com", "bare origin"),
        ("https://api.example.com/v1", "api.example.com", "without a path"),
    ],
)
def test_refused_origins(url: str, confirm: str | None, message: str) -> None:
    with pytest.raises(ToolError, match=message.replace("(", r"\(").replace(")", r"\)")):
        check_origin(url, confirm, "--x")


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "127.0.0.2", "localhost.example.com", "[::ffff:127.0.0.1]"],  # noqa: S104 (a target, not a bind)
)
def test_only_the_three_local_hosts_skip_https_and_confirmation(host: str) -> None:
    # Anything outside 127.0.0.1 / localhost / ::1 is a remote target, however local it looks.
    with pytest.raises(ToolError, match="https"):
        check_origin(f"http://{host}:8000", None, "--x")


def test_refusals_never_echo_credentials_in_the_url() -> None:
    with pytest.raises(ToolError) as caught:
        check_origin(f"https://u:{PASSWORD}@api.example.com", "api.example.com", "--x")
    assert PASSWORD not in str(caught.value)


def test_publishable_key_rules() -> None:
    assert check_publishable_key(" sb_publishable_abc ") == "sb_publishable_abc"
    for bad in ("sb_publishable_", "anon-key", "eyJhbGciOi.jwt.legacy"):
        with pytest.raises(ToolError, match="sb_publishable_"):
            check_publishable_key(bad)
    with pytest.raises(ToolError, match="secret key") as caught:
        check_publishable_key("sb_secret_canary")
    assert "sb_secret_canary" not in str(caught.value)


def test_describe_secret_input_shows_only_the_length() -> None:
    assert describe_secret_input(PASSWORD) == f"received {len(PASSWORD)} chars"


def _auth(handler: httpx.MockTransport) -> httpx.Client:
    return client("https://project.example.com", handler)


def test_sign_in_returns_the_token_and_sends_the_publishable_key() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"access_token": TOKEN})

    with _auth(httpx.MockTransport(handle)) as auth:
        assert sign_in(auth, "sb_publishable_x", "a@example.com", PASSWORD) == TOKEN
    request = seen[0]
    assert request.url.path == "/auth/v1/token"
    assert request.url.params["grant_type"] == "password"
    assert request.headers["apikey"] == "sb_publishable_x"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(400, json={"error_description": f"bad {PASSWORD}"}),
        httpx.Response(200, json={"no": "token"}),
        httpx.Response(200, json={"access_token": ""}),
        httpx.Response(200, text=f"not json {PASSWORD}"),
        httpx.Response(302, headers={"location": "https://evil.example.com"}),
    ],
)
def test_sign_in_failures_carry_no_body(response: httpx.Response) -> None:
    with (
        _auth(httpx.MockTransport(lambda _r: response)) as auth,
        pytest.raises(ToolError) as caught,
    ):
        sign_in(auth, "sb_publishable_x", "a@example.com", PASSWORD)
    assert PASSWORD not in str(caught.value)


def test_sign_in_network_error_by_type_only() -> None:
    def handle(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {PASSWORD}")

    with (
        _auth(httpx.MockTransport(handle)) as auth,
        pytest.raises(ToolError, match=r"Sign-in failed \(ConnectError\)") as caught,
    ):
        sign_in(auth, "sb_publishable_x", "a@example.com", PASSWORD)
    assert PASSWORD not in str(caught.value)


def test_client_ignores_environment_proxies_and_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    with client("https://x.example.com") as made:
        assert made.follow_redirects is False
        assert made._trust_env is False


def test_json_body_is_empty_for_non_objects() -> None:
    assert json_body(httpx.Response(200, json=[1, 2])) == {}
    assert json_body(httpx.Response(200, text="<html>")) == {}
    assert json_body(httpx.Response(200, json={"a": 1})) == {"a": 1}
