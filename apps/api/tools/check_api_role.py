"""Check a database role on a hosted project after setup (A2, 0.5b; po_worker: M1 PR 11).

Runs on the operator's machine only; never deployed. Connects with the role's own
connection string (the one Railway will use). `--role` picks the profile (default po_api).

po_api (the API, ADR 0003):
  - logs in over TLS, on PostgreSQL >= 16;
  - can log in but is NOINHERIT, not superuser, no BYPASSRLS / CREATEROLE / CREATEDB /
    REPLICATION, and is a member of `authenticated` only (SET, never INHERIT);
  - cannot read a tenant table on its own (fail closed);
  - can switch to `authenticated` per transaction, where RLS shows it nothing;
  - carries its own statement / idle-in-transaction timeouts;
  - rejects the local well-known password (non-local targets only).

po_worker (the worker, ADR 0013; plan Q-PR11-12):
  - logs in over TLS, on PostgreSQL >= 16, with the same "login only" attributes;
  - is a member of no role at all, and can't switch to `authenticated`;
  - is refused `organizations`, `memberships`, documents.original_filename and
    documents.sender_email;
  - starts without the org setting, and then sees 0 rows in jobs, documents,
    extractions and llm_calls (org-scoped policies fail closed);
  - can EXECUTE exactly private.claim_job in public and private. It never calls it: on a
    hosted project that would sweep or claim real jobs;
  - has nothing more through PUBLIC, whose hosted defaults may differ from the local stack
    pgTAP checks: USAGE on exactly public and private, no other function in any schema it
    can use, no privilege on any other table or view (catalog reads only);
  - carries the 8 s / 15 s role timeouts and rejects its local well-known password.

Both report whether the role can create temp tables (A4, informational).

Usage (from apps/api, PowerShell):
    uv run python -m tools.check_api_role [--role po_worker] [--ca-file prod-ca-2021.crt]
It asks for the connection string with hidden input, e.g. the Supavisor session-mode
URL postgresql://po_api.<ref>:<password>@<pooler-host>:5432/postgres
Runbook: docs/runbooks/supabase-project.md
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import ssl
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlunsplit

import asyncpg

Role = Literal["po_api", "po_worker"]
# The only roles these tools accept (an allow-list: a role name is never free text in SQL).
ROLES: tuple[Role, ...] = ("po_api", "po_worker")
# From supabase/roles.sql (public, local-only); they must never work in the cloud.
LOCAL_PASSWORDS: dict[Role, str] = {
    "po_api": "po_api_local_only",
    "po_worker": "po_worker_local_only",
}
LOCAL_PASSWORD = LOCAL_PASSWORDS["po_api"]
# po_worker's tenant tables (ADR 0013): without the org setting it must see none of them.
# Fixed queries, one per table (no name is ever formatted into SQL).
WORKER_TABLE_COUNTS = (
    ("jobs", "select count(*) from public.jobs"),
    ("documents", "select count(*) from public.documents"),
    ("extractions", "select count(*) from public.extractions"),
    ("llm_calls", "select count(*) from public.llm_calls"),
)
WORKER_EXECUTE = ["private.claim_job(text,integer)"]
WORKER_SCHEMAS = ["private", "public"]
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
WEAK_SSLMODES = frozenset({"disable", "allow", "prefer"})
CONNECT_TIMEOUT_SECONDS = 15.0

Status = Literal["PASS", "FAIL", "INFO", "SKIP"]


class ToolError(Exception):
    """A failure to report to the operator (exit code 1)."""


@dataclass(frozen=True, slots=True)
class Result:
    name: str
    status: Status
    detail: str


@dataclass(frozen=True, slots=True)
class Target:
    url: str
    host: str
    user: str
    role: Role = "po_api"
    # None locally; for cloud targets, TLS is always on (verified when a CA file is given).
    ssl_context: ssl.SSLContext | None = field(default=None, compare=False)

    @property
    def is_local(self) -> bool:
        return self.host in LOCAL_HOSTS


def tls_context(ca_file: str | None) -> ssl.SSLContext:
    """TLS for cloud targets: verify-full with the project's CA, else encrypted-only."""
    if ca_file:
        context = ssl.create_default_context(cafile=ca_file)  # verifies chain + hostname
    else:
        context = ssl.create_default_context()
        # Without the Supabase CA the chain can't be verified: still encrypted, never
        # plain text (asyncpg's default `prefer` would fall back to no TLS at all).
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def check_role(role: str) -> Role:
    """The role if it is on the allow-list, else a ToolError."""
    for known in ROLES:
        if role == known:
            return known
    raise ToolError(f"Unknown role (allowed: {', '.join(ROLES)}).")


def parse_target(url: str, ca_file: str | None = None, role: str = "po_api") -> Target:
    checked = check_role(role)
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql") or not parts.hostname:
        raise ToolError("Expected a postgresql:// connection string.")
    user = unquote(parts.username or "")
    # Supavisor addresses a role as `<role>.<project-ref>`.
    if user.split(".", 1)[0] != checked:
        raise ToolError(
            f"This checks the role {checked}: the user must be {checked} (or {checked}.<ref>)."
        )
    if not parts.password:
        raise ToolError("The connection string has no password.")
    sslmode = (parse_qs(parts.query).get("sslmode") or [""])[0].lower()
    if sslmode in WEAK_SSLMODES:
        raise ToolError(f"sslmode={sslmode} would allow an unencrypted connection; remove it.")
    host = parts.hostname
    context = None if host in LOCAL_HOSTS else tls_context(ca_file)
    return Target(url=url, host=host, user=user, role=checked, ssl_context=context)


def with_password(url: str, password: str) -> str:
    """The same connection string with another password (for the rejection check)."""
    parts = urlsplit(url)
    user = parts.username or ""
    # Keep host[:port] exactly as written (IPv6 literals keep their brackets).
    hostport = parts.netloc.rsplit("@", 1)[1]
    netloc = f"{user}:{quote(password, safe='')}@{hostport}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def is_auth_failure(error: BaseException) -> bool:
    """SQLSTATE class 28: invalid authorization (wrong password, unknown user)."""
    return str(getattr(error, "sqlstate", "") or "").startswith("28")


Connect = Callable[[str, "ssl.SSLContext | None"], Awaitable[Any]]


async def _connect(url: str, ssl_context: ssl.SSLContext | None) -> Any:
    # statement_cache_size=0: safe through any pooler mode (A2).
    return await asyncpg.connect(
        url,
        timeout=CONNECT_TIMEOUT_SECONDS,
        statement_cache_size=0,
        ssl=ssl_context if ssl_context is not None else False,
    )


def _error(name: str, error: BaseException) -> Result:
    sqlstate = getattr(error, "sqlstate", None)
    suffix = f", SQLSTATE {sqlstate}" if sqlstate else ""
    return Result(name, "FAIL", f"{type(error).__name__}{suffix}")


async def _login_checks(conn: Any, role: Role) -> list[Result]:
    """Both profiles: who logged in, the server version, and no extra role attributes."""
    results: list[Result] = []

    current = await conn.fetchval("select current_user")
    results.append(
        Result("current user", "PASS" if current == role else "FAIL", f"current_user = {current}")
    )

    version = int(await conn.fetchval("show server_version_num"))
    results.append(
        Result("PostgreSQL >= 16", "PASS" if version >= 160000 else "FAIL", f"{version}")
    )

    attrs = await conn.fetchrow(
        "select rolcanlogin, rolinherit, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb,"
        " rolreplication from pg_roles where rolname = current_user"
    )
    if attrs is None:
        results.append(Result("role attributes", "FAIL", "role not found"))
    else:
        powers = {k.removeprefix("rol"): v for k, v in attrs.items() if k != "rolcanlogin"}
        ok = attrs["rolcanlogin"] and not any(powers.values())
        on = [name for name, value in powers.items() if value]
        results.append(
            Result(
                "login only: NOINHERIT, no super/bypassrls/createrole/createdb/replication",
                "PASS" if ok else "FAIL",
                "nothing extra" if not on else "has: " + ", ".join(on),
            )
        )
    return results


_MEMBERSHIPS = (
    "select r.rolname, m.inherit_option, m.set_option from pg_auth_members m"
    " join pg_roles r on r.oid = m.roleid where m.member = current_user::regrole"
    " order by 1"
)


async def _timeouts(conn: Any) -> Result:
    statement = await conn.fetchval("show statement_timeout")
    idle = await conn.fetchval("show idle_in_transaction_session_timeout")
    return Result(
        "role timeouts",
        "PASS" if (statement, idle) == ("8s", "15s") else "FAIL",
        f"statement_timeout={statement} idle_in_transaction={idle}",
    )


async def _temp(conn: Any) -> Result:
    temp = await conn.fetchval(
        "select has_database_privilege(current_user, current_database(), 'TEMP')"
    )
    return Result("TEMP privilege (A4)", "INFO", f"can create temp tables: {temp}")


async def _role_checks(conn: Any) -> list[Result]:
    results = await _login_checks(conn, "po_api")

    memberships = await conn.fetch(_MEMBERSHIPS)
    found = [(m["rolname"], m["inherit_option"], m["set_option"]) for m in memberships]
    results.append(
        Result(
            "member of authenticated only (SET, not INHERIT)",
            "PASS" if found == [("authenticated", False, True)] else "FAIL",
            ", ".join(f"{n}(inherit={i}, set={s})" for n, i, s in found) or "no memberships",
        )
    )

    try:
        await conn.fetchval("select count(*) from public.organizations")
        results.append(Result("no access of its own", "FAIL", "po_api read organizations directly"))
    except asyncpg.InsufficientPrivilegeError:
        results.append(
            Result("no access of its own", "PASS", "permission denied without a role switch")
        )

    async with conn.transaction():
        await conn.execute("select set_config('role', 'authenticated', true)")
        visible = await conn.fetchval("select count(*) from public.organizations")
    results.append(
        Result(
            "switch to authenticated (RLS applies)",
            "PASS" if visible == 0 else "FAIL",
            f"{visible} organizations visible without JWT claims",
        )
    )

    results.append(await _timeouts(conn))
    results.append(await _temp(conn))
    return results


async def _refused(conn: Any, name: str, query: str) -> Result:
    """PASS only when the query is refused with permission denied (42501)."""
    try:
        await conn.fetchval(query)
    except asyncpg.InsufficientPrivilegeError:
        return Result(name, "PASS", "permission denied")
    except asyncpg.PostgresError as error:
        return _error(name, error)
    return Result(name, "FAIL", "the query was allowed")


# Fixed queries only (no input reaches SQL).
_WORKER_REFUSED = (
    ("no access to organizations", "select count(*) from public.organizations"),
    ("no access to memberships", "select count(*) from public.memberships"),
    (
        "no access to documents.original_filename",
        "select d.original_filename from public.documents d where false",
    ),
    (
        "no access to documents.sender_email",
        "select d.sender_email from public.documents d where false",
    ),
)
_ORG_SETTING = "select nullif(pg_catalog.current_setting('po.worker_org_id', true), '')"
_WORKER_EXECUTABLE = (
    "select p.oid::regprocedure::text from pg_catalog.pg_proc p"
    " join pg_catalog.pg_namespace n on n.oid = p.pronamespace"
    " where n.nspname in ('public', 'private')"
    " and pg_catalog.has_function_privilege(current_user, p.oid, 'EXECUTE')"
    " order by 1"
)
# The whole surface, whatever PUBLIC grants on the hosted project (`sec` L-2): schemas the
# role can use, except the system catalogs and this session's own temporary schemas. Four
# plain literals that repeat the schema rule, so no SQL is ever assembled.
_WORKER_SCHEMAS = """
select n.nspname::text
from pg_catalog.pg_namespace n
where n.nspname not in ('pg_catalog', 'information_schema')
  and n.oid <> pg_catalog.pg_my_temp_schema()
  and not exists (
    select 1 from pg_catalog.pg_namespace t
    where t.oid = pg_catalog.pg_my_temp_schema()
      and n.nspname::text = pg_catalog.replace(t.nspname::text, 'pg_temp_', 'pg_toast_temp_')
  )
  and pg_catalog.has_schema_privilege(current_user, n.oid, 'USAGE')
order by 1
"""
# Names built from the catalog, not regprocedure: that drops a schema on the search_path.
_WORKER_REACHABLE_FUNCTIONS = """
select n.nspname || '.' || p.proname || '('
       || pg_catalog.replace(pg_catalog.oidvectortypes(p.proargtypes), ', ', ',') || ')'
from pg_catalog.pg_proc p
join pg_catalog.pg_namespace n on n.oid = p.pronamespace
where n.nspname not in ('pg_catalog', 'information_schema')
  and n.oid <> pg_catalog.pg_my_temp_schema()
  and not exists (
    select 1 from pg_catalog.pg_namespace t
    where t.oid = pg_catalog.pg_my_temp_schema()
      and n.nspname::text = pg_catalog.replace(t.nspname::text, 'pg_temp_', 'pg_toast_temp_')
  )
  and pg_catalog.has_schema_privilege(current_user, n.oid, 'USAGE')
  and pg_catalog.has_function_privilege(current_user, p.oid, 'EXECUTE')
order by 1
"""
_WORKER_OTHER_RELATIONS = """
select n.nspname || '.' || c.relname
from pg_catalog.pg_class c
join pg_catalog.pg_namespace n on n.oid = c.relnamespace
where n.nspname not in ('pg_catalog', 'information_schema')
  and n.oid <> pg_catalog.pg_my_temp_schema()
  and not exists (
    select 1 from pg_catalog.pg_namespace t
    where t.oid = pg_catalog.pg_my_temp_schema()
      and n.nspname::text = pg_catalog.replace(t.nspname::text, 'pg_temp_', 'pg_toast_temp_')
  )
  and pg_catalog.has_schema_privilege(current_user, n.oid, 'USAGE')
  and c.relkind in ('r', 'p', 'v', 'm', 'f')
  and not (n.nspname = 'public' and c.relname in ('jobs', 'documents', 'extractions', 'llm_calls'))
  and (
    pg_catalog.has_table_privilege(
      current_user, c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
    or pg_catalog.has_any_column_privilege(
      current_user, c.oid, 'SELECT, INSERT, UPDATE, REFERENCES')
  )
order by 1
"""
# CREATE doesn't need USAGE, so it is asked of every schema (`sec` D-1).
_WORKER_CREATE = """
select 'the database'
where pg_catalog.has_database_privilege(current_user, pg_catalog.current_database(), 'CREATE')
union all
select n.nspname::text
from pg_catalog.pg_namespace n
where n.nspname not in ('pg_catalog', 'information_schema')
  and n.oid <> pg_catalog.pg_my_temp_schema()
  and not exists (
    select 1 from pg_catalog.pg_namespace t
    where t.oid = pg_catalog.pg_my_temp_schema()
      and n.nspname::text = pg_catalog.replace(t.nspname::text, 'pg_temp_', 'pg_toast_temp_')
  )
  and pg_catalog.has_schema_privilege(current_user, n.oid, 'CREATE')
order by 1
"""
# (check, fixed query, exactly the names it must return)
_WORKER_SURFACE: tuple[tuple[str, str, list[str]], ...] = (
    ("USAGE on schemas: exactly private, public", _WORKER_SCHEMAS, WORKER_SCHEMAS),
    (
        "EXECUTE in every usable schema: exactly private.claim_job (not called)",
        _WORKER_REACHABLE_FUNCTIONS,
        WORKER_EXECUTE,
    ),
    ("no privilege on other tables or views", _WORKER_OTHER_RELATIONS, []),
    ("no CREATE on the database or any schema", _WORKER_CREATE, []),
)


async def _worker_checks(conn: Any) -> list[Result]:
    """po_worker's profile (Q-PR11-12). Never calls private.claim_job (it would claim jobs)."""
    results = await _login_checks(conn, "po_worker")

    memberships = await conn.fetch(_MEMBERSHIPS)
    names = [m["rolname"] for m in memberships]
    results.append(
        Result(
            "member of no role",
            "PASS" if not names else "FAIL",
            "no memberships" if not names else "member of: " + ", ".join(names),
        )
    )

    for name, query in _WORKER_REFUSED:
        results.append(await _refused(conn, name, query))

    setting = await conn.fetchval(_ORG_SETTING)
    results.append(
        Result(
            "org setting unset at login",
            "PASS" if setting is None else "FAIL",
            "po.worker_org_id unset" if setting is None else "po.worker_org_id is set at login",
        )
    )
    for table, query in WORKER_TABLE_COUNTS:
        name = f"{table}: 0 rows without the org setting"
        try:
            visible = await conn.fetchval(query)
        except asyncpg.PostgresError as error:
            results.append(_error(name, error))
            continue
        results.append(Result(name, "PASS" if visible == 0 else "FAIL", f"{visible} rows visible"))

    executable = [row[0] for row in await conn.fetch(_WORKER_EXECUTABLE)]
    results.append(
        Result(
            "EXECUTE in public/private: exactly private.claim_job (not called)",
            "PASS" if executable == WORKER_EXECUTE else "FAIL",
            ", ".join(executable) or "none",
        )
    )
    for name, query, expected in _WORKER_SURFACE:
        found = [row[0] for row in await conn.fetch(query)]
        results.append(
            Result(name, "PASS" if found == expected else "FAIL", ", ".join(found) or "none")
        )

    try:
        async with conn.transaction():
            await conn.execute("set local role authenticated")
        results.append(Result("cannot switch to authenticated", "FAIL", "set role succeeded"))
    except asyncpg.InsufficientPrivilegeError:
        results.append(Result("cannot switch to authenticated", "PASS", "permission denied"))
    except asyncpg.PostgresError as error:
        results.append(_error("cannot switch to authenticated", error))

    results.append(await _timeouts(conn))
    results.append(await _temp(conn))
    return results


_PROFILES: dict[Role, Callable[[Any], Awaitable[list[Result]]]] = {
    "po_api": _role_checks,
    "po_worker": _worker_checks,
}


async def run_checks(target: Target, connect: Connect = _connect) -> list[Result]:
    try:
        conn = await connect(target.url, target.ssl_context)
    except Exception as error:  # reported by type only, never with details
        return [_error("login", error)]

    tls = "TLS off (local)" if target.is_local else "TLS on"
    results = [Result("login", "PASS", f"connected to {target.host} as {target.user}, {tls}")]
    try:
        results += await _PROFILES[target.role](conn)
    except asyncpg.PostgresError as error:
        results.append(_error("role checks stopped", error))
    finally:
        await conn.close()

    if target.is_local:
        results.append(Result("local password rejected", "SKIP", "local target uses that password"))
        return results
    try:
        local = LOCAL_PASSWORDS[target.role]
        other = await connect(with_password(target.url, local), target.ssl_context)
    except Exception as error:  # only an auth refusal proves the password is rejected
        if is_auth_failure(error):
            results.append(Result("local password rejected", "PASS", "login refused (auth error)"))
        else:
            results.append(_error("local password rejected (inconclusive)", error))
    else:
        await other.close()
        results.append(
            Result("local password rejected", "FAIL", "the local well-known password works here")
        )
    return results


def main(argv: list[str] | None = None, prompt: Callable[[str], str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.check_api_role")
    parser.add_argument(
        "--ca-file", help="Supabase CA certificate (Dashboard → Database → SSL) for verify-full"
    )
    parser.add_argument(
        "--role", choices=ROLES, default="po_api", help="the role to check (default: po_api)"
    )
    args = parser.parse_args(argv)
    # Hidden prompt only: no env var or argument, so the password never lands in
    # shell history (owner rule; sec L2, 0.5b).
    ask = prompt if prompt is not None else (getpass.getpass if sys.stdin.isatty() else None)
    try:
        if ask is None:
            raise ToolError(
                "Run this in an interactive terminal: it asks for the connection string."
            )
        raw = ask(f"{args.role} connection string (input hidden): ").strip()
        # Hidden prompts are easy to mis-paste: confirm what arrived, never its content.
        starts = "yes" if raw.startswith(("postgresql://", "postgres://")) else "no"
        print(f"received {len(raw)} chars, starts with postgresql://: {starts}")
        target = parse_target(raw, args.ca_file, args.role)
        results = asyncio.run(run_checks(target))
    except ToolError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    width = max(len(r.name) for r in results)
    for result in results:
        print(f"{result.status:<4}  {result.name:<{width}}  {result.detail}")
    if not target.is_local and not args.ca_file:
        print("\nnote: TLS was encrypted, but the certificate wasn't verified (use --ca-file).")
    failed = [r for r in results if r.status == "FAIL"]
    print(f"\n{'FAILED' if failed else 'OK'}: {len(failed)} failing check(s).")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
