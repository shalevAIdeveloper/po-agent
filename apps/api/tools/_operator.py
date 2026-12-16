"""Shared pieces of the owner-only HTTP tools (M1 PR 16a: `deployed_smoke`,
`hosted_storage_check`). Never deployed, never run by agents or CI.

- Targets: an http(s) origin; https unless localhost; any non-local host must be confirmed
  with `--confirm-host <host>`, so a command copied from local can't silently hit a project.
- The publishable key is public, but a secret key (`sb_secret_...`) is refused before any
  request: these tools act only as a signed-in member.
- Passwords come from a hidden prompt only (no argument, no environment variable); after
  the prompt only the number of characters received is printed.
- HTTP: no proxy or CA settings from the environment (`trust_env=False`), no redirects.
  Errors carry a status code and a fixed text, never a response body (it can echo data).
"""

from __future__ import annotations

import getpass
import sys
from collections.abc import Callable
from typing import Any, Final
from urllib.parse import urlsplit

import httpx

LOCAL_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
TIMEOUT_SECONDS: Final = 30.0
PUBLISHABLE_PREFIX: Final = "sb_publishable_"


class ToolError(Exception):
    """A failure to report to the operator (exit code 1). Its text never holds a secret."""


def check_origin(url: str, confirm_host: str | None, name: str) -> str:
    """`url` without a trailing slash, once scheme, host and confirmation are right."""
    url = url.strip().rstrip("/")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("http", "https") or not host:
        raise ToolError(f"{name} must be an http(s) origin.")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ToolError(f"{name} must be a bare origin (no credentials, query or fragment).")
    if parts.path not in ("", "/"):
        raise ToolError(f"{name} must be an origin without a path.")
    if host not in LOCAL_HOSTS:
        if parts.scheme != "https":
            raise ToolError(f"{name}: non-local targets must use https.")
        if confirm_host != host:
            raise ToolError(
                f"{name} is {host}. Re-run with --confirm-host {host} to confirm the target."
            )
    return url


def check_publishable_key(key: str) -> str:
    key = key.strip()
    if key.startswith("sb_secret_"):
        raise ToolError("That is a secret key. These tools use the publishable key only.")
    if not key.startswith(PUBLISHABLE_PREFIX) or len(key) <= len(PUBLISHABLE_PREFIX):
        raise ToolError("--publishable-key must be the project's sb_publishable_... key.")
    return key


def describe_secret_input(value: str) -> str:
    return f"received {len(value)} chars"


def hidden_prompt() -> Callable[[str], str] | None:
    """getpass when interactive; None otherwise (the tools then refuse to run)."""
    return getpass.getpass if sys.stdin.isatty() else None


def client(base_url: str, transport: httpx.BaseTransport | None = None) -> httpx.Client:
    return httpx.Client(
        base_url=base_url,
        timeout=TIMEOUT_SECONDS,
        trust_env=False,
        follow_redirects=False,
        transport=transport,
    )


def sign_in(auth: httpx.Client, publishable_key: str, email: str, password: str) -> str:
    """A member's access token (GoTrue password grant). The token stays in memory."""
    try:
        response = auth.post(
            "/auth/v1/token",
            params={"grant_type": "password"},
            headers={"apikey": publishable_key},
            json={"email": email, "password": password},
        )
    except httpx.HTTPError as error:
        raise ToolError(f"Sign-in failed ({type(error).__name__}).") from None
    if response.status_code != 200:
        raise ToolError(f"Sign-in failed (HTTP {response.status_code}).")
    token = json_body(response).get("access_token")
    if not isinstance(token, str) or not token:
        raise ToolError("Sign-in answered without an access token.")
    return token


def json_body(response: httpx.Response) -> dict[str, Any]:
    """The JSON object of a response, or {} (never raises with the body in the text)."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}
