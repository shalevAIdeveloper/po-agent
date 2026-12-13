"""Integration tests only ever run against the local stack (`sec` D-3, M1 PR 11)."""

import pytest

from tests.integration_support import require_env

NAME = "INTEGRATION_DATABASE_URL"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::1]"])
def test_a_local_database_url_is_returned(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    url = f"postgresql://postgres:pw@{host}:54322/postgres"
    monkeypatch.setenv(NAME, url)

    assert require_env(NAME) == url


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://postgres:canary@db.example.com:5432/postgres",
        "postgresql://postgres:canary@127.0.0.1.example.com/postgres",
        "postgresql://postgres:canary@127.0.0.1,db.example.com/postgres",
        "postgresql://127.0.0.1:canary@db.example.com/postgres",
        "postgresql://postgres:canary@127.0.0.1/postgres?host=db.example.com",
        "postgresql:///postgres?host=db.example.com&password=canary",
        # urlsplit raises ValueError on an unclosed IPv6 bracket (T0 mutant I3, M1 PR 12).
        "postgresql://postgres:canary@[::1/postgres",
        "canary",
    ],
)
def test_any_other_database_url_fails_without_printing_it(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv(NAME, url)

    with pytest.raises(pytest.fail.Exception) as error:
        require_env(NAME)

    assert "canary" not in str(error.value)


def test_other_variables_are_not_checked_for_a_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("INTEGRATION_SUPABASE_PUBLISHABLE_KEY", "value")

    assert require_env("INTEGRATION_SUPABASE_PUBLISHABLE_KEY") == "value"
