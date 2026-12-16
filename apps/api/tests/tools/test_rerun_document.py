"""tools/rerun_document.py without a database (M1 PR 16a T5).

The owner's addition (2026-12-16): only the dev project or a local stack, even with
`--confirm-host`, and the password or the full connection string never appear in output,
logs or exception text.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import asyncpg
import pytest

from tools import rerun_document as tool
from tools.check_api_role import ToolError

PASSWORD = "CanaryPassw0rdNeverShown"
DEV_POOLER = "aws-0-us-east-1.pooler.supabase.com"
DEV_URL = f"postgresql://postgres.ynscpsuhflxyklsfhdei:{PASSWORD}@{DEV_POOLER}:5432/postgres"
DIRECT_URL = f"postgresql://postgres:{PASSWORD}@db.ynscpsuhflxyklsfhdei.supabase.co:5432/postgres"
LOCAL_URL = f"postgresql://postgres:{PASSWORD}@127.0.0.1:54322/postgres"
OTHER_REF_URL = f"postgresql://postgres.abcdefghijklmnopqrst:{PASSWORD}@{DEV_POOLER}:5432/postgres"
OTHER_DIRECT_URL = (
    f"postgresql://postgres:{PASSWORD}@db.abcdefghijklmnopqrst.supabase.co:5432/postgres"
)
FOREIGN_URL = f"postgresql://postgres:{PASSWORD}@db.example.com:5432/postgres"
DOC = UUID("0b8f4f4e-7f1c-4d55-9f43-3c1d1c2a9e10")
ORG = UUID("5d1e5a8e-1a2b-4c3d-8e9f-0a1b2c3d4e5f")
JOB = UUID("9a7c3b1d-2e4f-4a6b-8c0d-1e2f3a4b5c6d")


@pytest.fixture
def ca_file() -> str:
    # Any PEM file the ssl module accepts as a CA bundle: the system default isn't needed.
    import certifi

    return certifi.where()


class FakeConn:
    def __init__(
        self,
        preflight: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        preflight_error: BaseException | None = None,
        rerun_error: BaseException | None = None,
    ) -> None:
        self.preflight = preflight
        self.result = result
        self.preflight_error = preflight_error
        self.rerun_error = rerun_error
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.isolation: str | None = None
        self.closed = False

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        self.calls.append((sql, args))
        if sql == tool.PREFLIGHT_SQL:
            if self.preflight_error:
                raise self.preflight_error
            return self.preflight
        assert sql == tool.RERUN_SQL
        assert self.isolation == "read_committed"
        if self.rerun_error:
            raise self.rerun_error
        return self.result

    def transaction(self, isolation: str) -> Any:
        @asynccontextmanager
        async def tx() -> Any:
            self.isolation = isolation
            yield
            self.isolation = None

        return tx()

    async def close(self) -> None:
        self.closed = True


def failed_row(code: str | None = "llm_timeout") -> dict[str, Any]:
    return {"status": "failed", "error_code": code, "org_id": ORG}


def _sqlstate(code: str) -> asyncpg.PostgresError:
    error = asyncpg.PostgresError(f"message with {PASSWORD} {DEV_URL}")
    error.sqlstate = code
    return error


def run_main(
    argv: list[str],
    url: str = DEV_URL,
    answer: str = "y",
    conn: FakeConn | None = None,
) -> tuple[int, FakeConn, list[Any]]:
    connection = conn or FakeConn(
        preflight=failed_row(), result={"document_id": DOC, "job_id": JOB}
    )
    targets: list[Any] = []

    async def connect(target: Any) -> FakeConn:
        targets.append(target)
        return connection

    code = tool.main(argv, prompt_secret=lambda _p: url, ask=lambda _p: answer, connect=connect)
    return code, connection, targets


def args(*extra: str) -> list[str]:
    return ["--document", str(DOC), "--actor", "owner@example.com", "--reason", "retry", *extra]


# --- the owner's addition: dev project only, nothing secret printed ------------------------


@pytest.mark.parametrize("url", [OTHER_REF_URL, OTHER_DIRECT_URL, FOREIGN_URL])
def test_another_project_is_refused_even_with_confirm_host(
    url: str, ca_file: str, capsys: pytest.CaptureFixture[str]
) -> None:
    host = url.split("@", 1)[1].split(":", 1)[0]
    code, conn, targets = run_main(args("--confirm-host", host, "--ca-file", ca_file), url=url)
    assert code == 1
    assert targets == [] and conn.calls == []  # refused before any connection
    err = capsys.readouterr().err
    assert "Only the dev project (ynscpsuhflxyklsfhdei)" in err


@pytest.mark.parametrize(
    ("url", "host"),
    [(DEV_URL, DEV_POOLER), (DIRECT_URL, "db.ynscpsuhflxyklsfhdei.supabase.co")],
)
def test_the_dev_project_is_accepted(url: str, host: str, ca_file: str) -> None:
    code, _conn, targets = run_main(args("--confirm-host", host, "--ca-file", ca_file), url=url)
    assert code == 0
    assert [t.host for t in targets] == [host]
    assert targets[0].ssl_context is not None


def test_a_pooler_user_with_a_dev_like_suffix_is_refused(ca_file: str) -> None:
    url = DEV_URL.replace("ynscpsuhflxyklsfhdei", "ynscpsuhflxyklsfhdeiX")
    code, _conn, targets = run_main(
        args("--confirm-host", DEV_POOLER, "--ca-file", ca_file), url=url
    )
    assert code == 1 and targets == []


def test_a_lookalike_pooler_domain_is_refused(ca_file: str) -> None:
    host = "evil.pooler.supabase.com.example.com"
    url = DEV_URL.replace(DEV_POOLER, host)
    code, _conn, targets = run_main(args("--confirm-host", host, "--ca-file", ca_file), url=url)
    assert code == 1 and targets == []


def test_local_needs_no_confirm_host_and_no_tls() -> None:
    code, _conn, targets = run_main(args(), url=LOCAL_URL)
    assert code == 0
    assert targets[0].is_local and targets[0].ssl_context is None


def test_dev_without_confirm_host_is_refused(ca_file: str) -> None:
    code, _conn, targets = run_main(args("--ca-file", ca_file))
    assert code == 1 and targets == []


def test_dev_with_a_wrong_confirm_host_is_refused(ca_file: str) -> None:
    code, _conn, targets = run_main(args("--confirm-host", "db.example.com", "--ca-file", ca_file))
    assert code == 1 and targets == []


def test_dev_without_a_ca_file_is_refused() -> None:
    code, _conn, targets = run_main(args("--confirm-host", DEV_POOLER))
    assert code == 1 and targets == []


def _all_paths(url: str, ca_file: str) -> Iterator[tuple[list[str], str, FakeConn | None]]:
    host = url.split("@", 1)[1].split(":", 1)[0]
    base = args("--confirm-host", host, "--ca-file", ca_file)
    yield base, "y", None
    yield base, "n", None
    yield base, "y", FakeConn(preflight=None)
    yield base, "y", FakeConn(preflight=failed_row(), rerun_error=_sqlstate("P0422"))
    yield base, "y", FakeConn(preflight=failed_row(), rerun_error=_sqlstate("XX000"))
    yield base, "y", FakeConn(preflight_error=_sqlstate("42501"))
    yield args("--ca-file", ca_file), "y", None  # missing --confirm-host
    yield args("--confirm-host", "wrong.example.com", "--ca-file", ca_file), "y", None


@pytest.mark.parametrize("url", [DEV_URL, DIRECT_URL, OTHER_REF_URL, FOREIGN_URL, LOCAL_URL])
def test_the_password_and_the_full_url_never_appear(
    url: str,
    ca_file: str,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    for argv, answer, conn in _all_paths(url, ca_file):
        run_main(argv, url=url, answer=answer, conn=conn)
    out, err = capsys.readouterr()
    logged = "\n".join(record.getMessage() for record in caplog.records)
    for text in (out, err, logged):
        assert PASSWORD not in text
        assert url not in text
        assert url.split("@", 1)[0] not in text  # scheme + user + password
    assert "received" in out  # only the length and the prefix of what was pasted


def test_target_repr_hides_the_url(ca_file: str) -> None:
    target = tool.resolve_target(DEV_URL, DEV_POOLER, ca_file)
    assert PASSWORD not in repr(target) and DEV_URL not in repr(target)


@pytest.mark.parametrize("url", [OTHER_REF_URL, FOREIGN_URL, "not a url " + PASSWORD])
def test_refusals_never_carry_the_url_in_the_exception(url: str, ca_file: str) -> None:
    with pytest.raises(ToolError) as caught:
        tool.resolve_target(url, "db.example.com", ca_file)
    text = f"{caught.value!s} {caught.value!r} {caught.value.__cause__!r}"
    assert PASSWORD not in text and url not in text


def test_a_connection_error_is_reported_by_type_only(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def boom(*_a: Any, **_k: Any) -> Any:
        raise OSError(f"could not reach {DEV_URL}")

    monkeypatch.setattr(asyncpg, "connect", boom)
    code = tool.main(args(), prompt_secret=lambda _p: LOCAL_URL, ask=lambda _p: "y")
    err = capsys.readouterr().err
    assert code == 1
    assert "Could not connect (OSError)" in err and PASSWORD not in err


# --- arguments ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "document", ["not-a-uuid", str(DOC).upper(), str(DOC).replace("-", ""), "{" + str(DOC) + "}"]
)
def test_document_must_be_a_canonical_uuid(document: str) -> None:
    with pytest.raises(ToolError, match="--document"):
        tool.parse_request(document, "owner", "retry")


@pytest.mark.parametrize(
    ("actor", "ok"),
    [
        ("a", True),
        (" a ", True),
        ("", False),
        ("   ", False),
        ("x" * 200, True),
        ("x" * 201, False),
        (" " + "x" * 200 + " ", True),
    ],
)
def test_actor_bounds_after_trimming(actor: str, ok: bool) -> None:
    if ok:
        assert tool.parse_request(str(DOC), actor, "retry").actor == actor.strip()
    else:
        with pytest.raises(ToolError, match="--actor"):
            tool.parse_request(str(DOC), actor, "retry")


@pytest.mark.parametrize(
    ("reason", "ok"),
    [
        ("abc", True),
        ("ab", False),
        (" ab ", False),
        ("  abc  ", True),
        ("x" * 500, True),
        ("x" * 501, False),
    ],
)
def test_reason_bounds_after_trimming(reason: str, ok: bool) -> None:
    if ok:
        assert tool.parse_request(str(DOC), "owner", reason).reason == reason.strip()
    else:
        with pytest.raises(ToolError, match="--reason"):
            tool.parse_request(str(DOC), "owner", reason)


@pytest.mark.parametrize(
    "bad",
    [
        "a\nb",
        "a\x00b",
        "a" + chr(0x200B) + "b",
        "a" + chr(0x2028) + "b",
        "a" + chr(0x2029) + "b",
        "a\x1bb",
    ],
)
def test_control_and_format_characters_are_refused(bad: str) -> None:
    with pytest.raises(ToolError, match="control or invisible"):
        tool.parse_request(str(DOC), bad, "retry")
    with pytest.raises(ToolError, match="control or invisible"):
        tool.parse_request(str(DOC), "owner", f"why {bad}")


def test_abbreviated_flags_are_refused() -> None:
    with pytest.raises(SystemExit):
        tool.main(["--doc", str(DOC), "--actor", "a", "--reason", "abc"])


def test_not_interactive_is_refused(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert tool.main(args()) == 1
    assert "interactively" in capsys.readouterr().err


# --- the flow -----------------------------------------------------------------------------


def test_preflight_shows_only_status_code_and_org_then_reruns(
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, conn, _targets = run_main(args(), url=LOCAL_URL)
    out = capsys.readouterr().out
    assert code == 0
    assert f"Document status: failed, error code: llm_timeout, org: {ORG}" in out
    assert f"Re-run queued: document {DOC}, job {JOB}. Audit row written." in out
    assert conn.calls == [
        (tool.PREFLIGHT_SQL, (DOC,)),
        (tool.RERUN_SQL, (DOC, "owner@example.com", "retry")),
    ]
    assert conn.closed


def test_preflight_reads_only_those_three_columns() -> None:
    columns = tool.PREFLIGHT_SQL.split(" from ", 1)[0]
    assert columns == "select d.status, d.error_code, d.org_id"


def test_declining_calls_nothing(capsys: pytest.CaptureFixture[str]) -> None:
    code, conn, _ = run_main(args(), url=LOCAL_URL, answer="")
    assert code == 0
    assert [sql for sql, _ in conn.calls] == [tool.PREFLIGHT_SQL]
    assert "Not re-run (declined)." in capsys.readouterr().out
    assert conn.closed


@pytest.mark.parametrize("answer", ["y", "Y", "yes", " YES "])
def test_yes_answers(answer: str) -> None:
    _code, conn, _ = run_main(args(), url=LOCAL_URL, answer=answer)
    assert len(conn.calls) == 2


@pytest.mark.parametrize("answer", ["n", "", "no", "yep", "ok"])
def test_anything_else_declines(answer: str) -> None:
    _code, conn, _ = run_main(args(), url=LOCAL_URL, answer=answer)
    assert len(conn.calls) == 1


def test_missing_document(capsys: pytest.CaptureFixture[str]) -> None:
    code, conn, _ = run_main(args(), url=LOCAL_URL, conn=FakeConn(preflight=None))
    assert code == 1
    assert "No document with that id" in capsys.readouterr().err
    assert len(conn.calls) == 1 and conn.closed


@pytest.mark.parametrize("sqlstate", sorted(tool.ERROR_MESSAGES))
def test_each_sqlstate_has_its_fixed_message(
    sqlstate: str, capsys: pytest.CaptureFixture[str]
) -> None:
    conn = FakeConn(preflight=failed_row(), rerun_error=_sqlstate(sqlstate))
    code, _, _ = run_main(args(), url=LOCAL_URL, conn=conn)
    err = capsys.readouterr().err
    assert code == 1
    assert tool.ERROR_MESSAGES[sqlstate] in err
    assert PASSWORD not in err and "Re-run queued" not in err
    assert conn.closed


def test_an_unmapped_sqlstate_is_reported_by_class_name(
    capsys: pytest.CaptureFixture[str],
) -> None:
    conn = FakeConn(preflight=failed_row(), rerun_error=_sqlstate("XX000"))
    code, _, _ = run_main(args(), url=LOCAL_URL, conn=conn)
    assert code == 1
    assert "Database error (PostgresError)." in capsys.readouterr().err


def test_upload_mismatch_message_names_the_follow_up() -> None:
    assert "M1-REUPLOAD-AFTER-MISMATCH" in tool.ERROR_MESSAGES["P0422"]


def test_is_dev_project_table() -> None:
    assert tool.is_dev_project(DEV_POOLER, "postgres.ynscpsuhflxyklsfhdei")
    assert tool.is_dev_project(
        "aws-1-us-east-2.pooler.supabase.com", "postgres.ynscpsuhflxyklsfhdei"
    )
    assert not tool.is_dev_project(DEV_POOLER, "postgres")
    assert not tool.is_dev_project(DEV_POOLER, "postgres.abcdefghijklmnopqrst")
    assert tool.is_dev_project("db.ynscpsuhflxyklsfhdei.supabase.co", "postgres")
    assert not tool.is_dev_project("db.abcdefghijklmnopqrst.supabase.co", "postgres")
    assert not tool.is_dev_project("ynscpsuhflxyklsfhdei.example.com", "postgres")
    assert not tool.is_dev_project(f"x.{DEV_POOLER}", "postgres.ynscpsuhflxyklsfhdei")
    # The direct host takes only the role itself or its dev pooler name.
    direct = "db.ynscpsuhflxyklsfhdei.supabase.co"
    assert tool.is_dev_project(direct, "postgres.ynscpsuhflxyklsfhdei")
    assert not tool.is_dev_project(direct, "postgres.abcdefghijklmnopqrst")
    assert not tool.is_dev_project(direct, "po_api")
    assert tool.is_dev_project(direct, "po_api", role="po_api")


@pytest.mark.parametrize(
    "host",
    ["0.0.0.0", "127.0.0.2", "localhost.example.com"],  # noqa: S104 (a target, not a bind)
)
def test_a_local_looking_host_is_not_local(host: str, ca_file: str) -> None:
    url = f"postgresql://postgres:{PASSWORD}@{host}:54322/postgres"
    with pytest.raises(ToolError, match="Only the dev project"):
        tool.resolve_target(url, host, ca_file)
