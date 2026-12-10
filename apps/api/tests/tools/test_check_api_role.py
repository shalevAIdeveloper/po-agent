import ssl
from typing import Any

import pytest

from tools import check_api_role as tool

CLOUD = "postgresql://po_api.abcdefghijklmnopqrst:hunter2@aws-0-us-east-1.pooler.supabase.com:5432/postgres"


@pytest.mark.parametrize(
    "url",
    ["postgresql://po_api:secret@127.0.0.1:54322/postgres", CLOUD, f"{CLOUD}?sslmode=require"],
)
def test_po_api_urls_are_accepted(url: str) -> None:
    target = tool.parse_target(f"  {url}  ")

    assert target.user.startswith("po_api")
    assert target.url == url


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("mysql://po_api:x@h/db", "postgresql://"),
        ("postgresql://postgres:x@h/postgres", "must be po_api"),
        ("postgresql://po_apix:x@h/postgres", "must be po_api"),
        ("postgresql://po_api@h/postgres", "no password"),
        (f"{CLOUD}?sslmode=disable", "sslmode=disable"),
        (f"{CLOUD}?sslmode=prefer", "sslmode=prefer"),
        (f"{CLOUD}?sslmode=ALLOW", "sslmode=allow"),
    ],
)
def test_other_urls_are_refused(url: str, message: str) -> None:
    with pytest.raises(tool.ToolError, match=message):
        tool.parse_target(url)


def test_local_targets_use_no_tls_and_cloud_targets_always_do() -> None:
    local = tool.parse_target("postgresql://po_api:x@localhost:54322/postgres")
    cloud = tool.parse_target(CLOUD)

    assert local.is_local and local.ssl_context is None
    assert not cloud.is_local
    assert isinstance(cloud.ssl_context, ssl.SSLContext)


def test_without_a_ca_file_tls_is_encrypted_but_unverified() -> None:
    context = tool.tls_context(None)

    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False


def test_with_a_ca_file_tls_is_verified(tmp_path: Any) -> None:
    # Any valid PEM bundle works for this check: use the system defaults' location if
    # present, else skip (the point is verify_mode + hostname checking, not the CA).
    paths = ssl.get_default_verify_paths()
    if not paths.cafile:
        pytest.skip("no default CA bundle file on this machine")

    context = tool.tls_context(paths.cafile)

    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


def test_with_password_swaps_only_the_password() -> None:
    url = "postgresql://po_api.ref:real%40pw@pooler.example.com:5432/postgres?sslmode=require"

    assert tool.with_password(url, "p@ss word") == (
        "postgresql://po_api.ref:p%40ss%20word@pooler.example.com:5432/postgres?sslmode=require"
    )


def test_with_password_keeps_ipv6_brackets() -> None:
    url = "postgresql://po_api:old@[2600:1f18::1]:5432/postgres"

    assert tool.with_password(url, "new") == "postgresql://po_api:new@[2600:1f18::1]:5432/postgres"


class _PgError(Exception):
    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("message with secret-host and hunter2")
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("sqlstate", "expected"), [("28P01", True), ("28000", True), ("08006", False), (None, False)]
)
def test_only_auth_errors_count_as_rejection(sqlstate: str | None, expected: bool) -> None:
    assert tool.is_auth_failure(_PgError(sqlstate)) is expected


class _Conn:
    """Answers the role checks like a correctly set-up cloud po_api."""

    async def fetchval(self, query: str) -> Any:
        answers = {
            "select current_user": "po_api",
            "show server_version_num": "170011",
            "show statement_timeout": "8s",
            "show idle_in_transaction_session_timeout": "15s",
        }
        if query in answers:
            return answers[query]
        if "has_database_privilege" in query:
            return True
        if "from public.organizations" in query and not getattr(self, "_switched", False):
            raise tool.asyncpg.InsufficientPrivilegeError("permission denied")
        return 0

    async def fetchrow(self, _query: str) -> dict[str, bool]:
        return {
            "rolcanlogin": True,
            "rolinherit": False,
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": False,
        }

    async def fetch(self, _query: str) -> list[dict[str, Any]]:
        return [{"rolname": "authenticated", "inherit_option": False, "set_option": True}]

    async def execute(self, _query: str) -> None:
        self._switched = True

    def transaction(self) -> "_Conn":
        return self

    async def __aenter__(self) -> "_Conn":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self._switched = False

    async def close(self) -> None:
        return None


def _connector(rejection: BaseException | None) -> Any:
    calls: list[str] = []

    async def connect(url: str, _ctx: ssl.SSLContext | None) -> Any:
        calls.append(url)
        if len(calls) == 2 and rejection is not None:
            raise rejection
        return _Conn()

    return connect


@pytest.mark.parametrize(
    ("rejection", "status", "name"),
    [
        (_PgError("28P01"), "PASS", "local password rejected"),
        (_PgError("08006"), "FAIL", "local password rejected (inconclusive)"),
        (OSError("network down"), "FAIL", "local password rejected (inconclusive)"),
        (None, "FAIL", "local password rejected"),
    ],
)
async def test_local_password_probe(
    rejection: BaseException | None, status: str, name: str
) -> None:
    results = await tool.run_checks(tool.parse_target(CLOUD), connect=_connector(rejection))

    last = results[-1]
    assert (last.name, last.status) == (name, status)
    assert all(r.status in ("PASS", "INFO") for r in results[:-1]), results
    assert "hunter2" not in repr(results)


async def test_a_failed_login_is_reported_without_details() -> None:
    async def refuse(_url: str, _ctx: ssl.SSLContext | None) -> object:
        raise OSError("connection refused to secret-host with password hunter2")

    results = await tool.run_checks(tool.parse_target(CLOUD), connect=refuse)

    assert results == [tool.Result("login", "FAIL", "OSError")]


def test_cli_without_a_terminal_is_an_error(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)

    assert tool.main([]) == 1
    assert "interactive terminal" in capsys.readouterr().err


def test_cli_confirms_the_paste_without_content(capsys: pytest.CaptureFixture[str]) -> None:
    pasted = "aws-0-us-east-1.pooler.supabase.com\r\n"  # a wrong, partial paste

    assert tool.main([], prompt=lambda _msg: pasted) == 1

    out = capsys.readouterr()
    assert "received 35 chars, starts with postgresql://: no" in out.out
    assert "pooler.supabase.com" not in out.out


def test_cli_never_prints_the_password(capsys: pytest.CaptureFixture[str]) -> None:
    code = tool.main([], prompt=lambda _msg: "postgresql://postgres:hunter2@h/postgres")

    out = capsys.readouterr()
    assert code == 1
    assert "hunter2" not in out.out + out.err


# --- --role po_worker (M1 PR 11, plan Q-PR11-12) ---------------------------------------

WORKER_CLOUD = (
    "postgresql://po_worker.abcdefghijklmnopqrst:hunter2@aws-0-us-east-1.pooler.supabase.com"
    ":5432/postgres"
)


def test_roles_are_an_allow_list_with_a_local_password_each() -> None:
    assert tool.ROLES == ("po_api", "po_worker")
    assert tool.LOCAL_PASSWORDS == {
        "po_api": "po_api_local_only",
        "po_worker": "po_worker_local_only",
    }
    assert tool.LOCAL_PASSWORD == "po_api_local_only"


@pytest.mark.parametrize(
    "role", ["postgres", "authenticated", "PO_WORKER", "po_worker ", "po_api; drop role x", ""]
)
def test_an_unknown_role_is_refused(role: str) -> None:
    with pytest.raises(tool.ToolError, match="Unknown role"):
        tool.check_role(role)
    with pytest.raises(tool.ToolError, match="Unknown role"):
        tool.parse_target("postgresql://postgres:x@h/postgres", role=role)


def test_cli_refuses_an_unknown_role_as_a_usage_error(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as exited:
        tool.main(["--role", "postgres"], prompt=lambda _msg: WORKER_CLOUD)

    assert exited.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://po_worker:secret@127.0.0.1:54322/postgres",
        WORKER_CLOUD,
        f"{WORKER_CLOUD}?sslmode=require",
    ],
)
def test_po_worker_urls_are_accepted_for_the_worker_role(url: str) -> None:
    target = tool.parse_target(url, role="po_worker")

    assert target.role == "po_worker"
    assert target.user.split(".", 1)[0] == "po_worker"


@pytest.mark.parametrize(
    ("url", "role", "message"),
    [
        (CLOUD, "po_worker", "must be po_worker"),
        ("postgresql://po_workerx:x@h/postgres", "po_worker", "must be po_worker"),
        ("postgresql://postgres.ref:x@h/postgres", "po_worker", "must be po_worker"),
        (WORKER_CLOUD, "po_api", "must be po_api"),
        (f"{WORKER_CLOUD}?sslmode=disable", "po_worker", "sslmode=disable"),
    ],
)
def test_the_url_user_must_be_the_checked_role(url: str, role: str, message: str) -> None:
    with pytest.raises(tool.ToolError, match=message):
        tool.parse_target(url, role=role)


def test_the_default_role_is_still_po_api() -> None:
    assert tool.parse_target(CLOUD).role == "po_api"


_WORKER_FUNCTIONS = ["private.claim_job(text,integer)"]


class _WorkerConn:
    """Answers like a correctly set-up cloud po_worker; `overrides` break one check each."""

    def __init__(self, **overrides: Any) -> None:
        self.o = overrides
        self.queries: list[str] = []

    def _denied(self, key: str) -> None:
        if not self.o.get(key):
            raise tool.asyncpg.InsufficientPrivilegeError("permission denied")

    async def fetchval(self, query: str) -> Any:
        self.queries.append(query)
        answers = {
            "select current_user": self.o.get("user", "po_worker"),
            "show server_version_num": "170011",
            "show statement_timeout": self.o.get("statement_timeout", "8s"),
            "show idle_in_transaction_session_timeout": "15s",
        }
        if query in answers:
            return answers[query]
        if "has_database_privilege" in query:
            return False
        if "po.worker_org_id" in query:
            return self.o.get("org_setting")
        if "public.organizations" in query:
            self._denied("organizations_readable")
            return 0
        if "public.memberships" in query:
            self._denied("memberships_readable")
            return 0
        if "original_filename" in query:
            self._denied("original_filename_readable")
            return None
        if "sender_email" in query:
            self._denied("sender_email_readable")
            return None
        table = query.removeprefix("select count(*) from public.")
        if table in ("jobs", "documents", "extractions", "llm_calls"):
            error = self.o.get(f"{table}_error")
            if error is not None:
                raise error
            return self.o.get(f"{table}_rows", 0)
        raise AssertionError(f"unexpected query: {query}")

    async def fetchrow(self, query: str) -> dict[str, bool]:
        self.queries.append(query)
        attrs = {
            "rolcanlogin": True,
            "rolinherit": False,
            "rolsuper": False,
            "rolbypassrls": False,
            "rolcreaterole": False,
            "rolcreatedb": False,
            "rolreplication": False,
        }
        return {**attrs, **self.o.get("attrs", {})}

    async def fetch(self, query: str) -> list[Any]:
        self.queries.append(query)
        if "pg_auth_members" in query:
            return [
                {"rolname": name, "inherit_option": False, "set_option": True}
                for name in self.o.get("memberships", [])
            ]
        if query == tool._WORKER_SCHEMAS:
            return [(name,) for name in self.o.get("schemas", ["private", "public"])]
        if query == tool._WORKER_REACHABLE_FUNCTIONS:
            return [(name,) for name in self.o.get("reachable", _WORKER_FUNCTIONS)]
        if query == tool._WORKER_OTHER_RELATIONS:
            return [(name,) for name in self.o.get("relations", [])]
        if query == tool._WORKER_CREATE:
            return [(name,) for name in self.o.get("creatable", [])]
        if query == tool._WORKER_EXECUTABLE:
            return [(name,) for name in self.o.get("functions", _WORKER_FUNCTIONS)]
        raise AssertionError(f"unexpected query: {query}")

    async def execute(self, query: str) -> None:
        self.queries.append(query)
        if query == "set local role authenticated" and not self.o.get("can_switch"):
            raise tool.asyncpg.InsufficientPrivilegeError("permission denied to set role")

    def transaction(self) -> "_WorkerConn":
        return self

    async def __aenter__(self) -> "_WorkerConn":
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def close(self) -> None:
        return None


def _worker_connector(conn: _WorkerConn, urls: list[str]) -> Any:
    async def connect(url: str, _ctx: ssl.SSLContext | None) -> Any:
        urls.append(url)
        if len(urls) == 2:
            raise _PgError("28P01")  # the local password is refused
        return conn

    return connect


async def _worker_results(conn: _WorkerConn, urls: list[str] | None = None) -> dict[str, Any]:
    target = tool.parse_target(WORKER_CLOUD, role="po_worker")
    results = await tool.run_checks(
        target, connect=_worker_connector(conn, [] if urls is None else urls)
    )
    return {r.name: r for r in results}


_WORKER_CHECKS = [
    "login",
    "current user",
    "PostgreSQL >= 16",
    "login only: NOINHERIT, no super/bypassrls/createrole/createdb/replication",
    "member of no role",
    "no access to organizations",
    "no access to memberships",
    "no access to documents.original_filename",
    "no access to documents.sender_email",
    "org setting unset at login",
    "jobs: 0 rows without the org setting",
    "documents: 0 rows without the org setting",
    "extractions: 0 rows without the org setting",
    "llm_calls: 0 rows without the org setting",
    "EXECUTE in public/private: exactly private.claim_job (not called)",
    "USAGE on schemas: exactly private, public",
    "EXECUTE in every usable schema: exactly private.claim_job (not called)",
    "no privilege on other tables or views",
    "no CREATE on the database or any schema",
    "cannot switch to authenticated",
    "role timeouts",
    "TEMP privilege (A4)",
    "local password rejected",
]


async def test_a_correct_po_worker_passes_its_own_profile() -> None:
    conn = _WorkerConn()
    urls: list[str] = []

    results = await _worker_results(conn, urls)

    assert list(results) == _WORKER_CHECKS
    assert {n: r.status for n, r in results.items() if r.status != "PASS"} == {
        "TEMP privilege (A4)": "INFO"
    }
    # The rejection probe uses po_worker's own local password, on the same URL.
    assert urls[1] == tool.with_password(WORKER_CLOUD, "po_worker_local_only")
    assert "hunter2" not in repr(results)


async def test_the_worker_profile_never_calls_claim_job_or_sets_the_org() -> None:
    conn = _WorkerConn()

    await _worker_results(conn)

    assert conn.queries
    assert [q for q in conn.queries if "claim_job" in q] == []
    assert [q for q in conn.queries if "set_config" in q] == []
    # The po_api profile's checks (authenticated switch, membership of it) aren't run.
    assert "select set_config('role', 'authenticated', true)" not in conn.queries


@pytest.mark.parametrize(
    ("overrides", "failing"),
    [
        ({"user": "po_api"}, "current user"),
        (
            {"attrs": {"rolbypassrls": True}},
            "login only: NOINHERIT, no super/bypassrls/createrole/createdb/replication",
        ),
        (
            {"attrs": {"rolinherit": True}},
            "login only: NOINHERIT, no super/bypassrls/createrole/createdb/replication",
        ),
        ({"memberships": ["authenticated"]}, "member of no role"),
        ({"memberships": ["po_api"]}, "member of no role"),
        ({"organizations_readable": True}, "no access to organizations"),
        ({"memberships_readable": True}, "no access to memberships"),
        ({"original_filename_readable": True}, "no access to documents.original_filename"),
        ({"sender_email_readable": True}, "no access to documents.sender_email"),
        ({"org_setting": "00000000-0000-0000-0000-000000000001"}, "org setting unset at login"),
        ({"jobs_rows": 1}, "jobs: 0 rows without the org setting"),
        ({"documents_rows": 2}, "documents: 0 rows without the org setting"),
        ({"extractions_rows": 1}, "extractions: 0 rows without the org setting"),
        ({"llm_calls_rows": 1}, "llm_calls: 0 rows without the org setting"),
        (
            {"jobs_error": tool.asyncpg.InsufficientPrivilegeError("denied")},
            "jobs: 0 rows without the org setting",
        ),
        (
            {"functions": [*_WORKER_FUNCTIONS, "private.register_document(uuid)"]},
            "EXECUTE in public/private: exactly private.claim_job (not called)",
        ),
        ({"functions": []}, "EXECUTE in public/private: exactly private.claim_job (not called)"),
        (
            {"schemas": ["extensions", "private", "public"]},
            "USAGE on schemas: exactly private, public",
        ),
        ({"schemas": ["private"]}, "USAGE on schemas: exactly private, public"),
        (
            {"reachable": ["extensions.http_get(text)", *_WORKER_FUNCTIONS]},
            "EXECUTE in every usable schema: exactly private.claim_job (not called)",
        ),
        (
            {"reachable": []},
            "EXECUTE in every usable schema: exactly private.claim_job (not called)",
        ),
        ({"relations": ["extensions.pg_stat_statements"]}, "no privilege on other tables or views"),
        ({"creatable": ["public"]}, "no CREATE on the database or any schema"),
        ({"creatable": ["the database"]}, "no CREATE on the database or any schema"),
        ({"can_switch": True}, "cannot switch to authenticated"),
        ({"statement_timeout": "0"}, "role timeouts"),
    ],
)
async def test_each_worker_check_fails_on_its_own(overrides: dict[str, Any], failing: str) -> None:
    results = await _worker_results(_WorkerConn(**overrides))

    assert {n for n, r in results.items() if r.status == "FAIL"} == {failing}


async def test_the_surface_checks_name_the_unexpected_objects() -> None:
    results = await _worker_results(
        _WorkerConn(
            schemas=["extensions", "private", "public"],
            reachable=["extensions.http_get(text)", *_WORKER_FUNCTIONS],
            relations=["extensions.pg_stat_statements"],
        )
    )

    assert (
        results["USAGE on schemas: exactly private, public"].detail == "extensions, private, public"
    )
    assert "extensions.http_get(text)" in (
        results["EXECUTE in every usable schema: exactly private.claim_job (not called)"].detail
    )
    assert (
        results["no privilege on other tables or views"].detail == "extensions.pg_stat_statements"
    )


async def test_the_worker_profile_reports_a_setting_value_by_presence_only() -> None:
    org = "00000000-0000-0000-0000-00000000abcd"

    results = await _worker_results(_WorkerConn(org_setting=org))

    assert org not in repr(results)


def test_cli_asks_for_the_worker_connection_string(
    capsys: pytest.CaptureFixture[str],
) -> None:
    asked: list[str] = []

    def prompt(message: str) -> str:
        asked.append(message)
        return "postgresql://po_api:hunter2@h/postgres"  # wrong role: refused before connecting

    assert tool.main(["--role", "po_worker"], prompt=prompt) == 1

    out = capsys.readouterr()
    assert asked == ["po_worker connection string (input hidden): "]
    assert "must be po_worker" in out.err
    assert "hunter2" not in out.out + out.err
