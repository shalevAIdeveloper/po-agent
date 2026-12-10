"""Environment for integration tests against a local Supabase stack (ADR 0005)."""

import os
from urllib.parse import urlsplit

import pytest

LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def require_env(name: str) -> str:
    """Skips locally when unset, but fails in CI so integration tests never pass by skipping.

    A ..._DATABASE_URL must be local: these tests write as `postgres` (schemas, grants,
    passwords), so a hosted URL left in the shell is refused. The URL is never printed.
    """
    value = os.environ.get(name)
    if value:
        if name.endswith("DATABASE_URL") and not _is_local(value):
            pytest.fail(f"{name} must point at the local stack")
        return value
    if os.environ.get("CI"):
        pytest.fail(f"{name} must be set when CI is set")
    pytest.skip(f"{name} not set (start local Supabase first)")


def _is_local(url: str) -> bool:
    try:
        parts = urlsplit(url)
        # A query string could name another host (`?host=`), so none is accepted.
        return parts.hostname in LOCAL_HOSTS and not parts.query
    except ValueError:
        return False
