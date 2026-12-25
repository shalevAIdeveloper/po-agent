"""The hosted `create role` statements match what pgTAP tests locally (M1 PR 11, T9).

Locally `supabase/roles.sql` creates po_api and po_worker before the migrations run, so
the migrations' `create role ... if not exists` branch is skipped and pgTAP 05/15 only
see roles.sql's attributes. On a hosted project the migration creates the role. A
mutation of the migration's attribute list (e.g. `bypassrls` or `inherit`) therefore
survives every pgTAP file; this pins both statements to the same safe attribute set.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = ROOT / "supabase" / "migrations"
ROLES_SQL = ROOT / "supabase" / "roles.sql"

# ADR 0013 / ADR 0004: a login role with no extra power; NOINHERIT.
EXPECTED = (
    "login",
    "noinherit",
    "nosuperuser",
    "nocreatedb",
    "nocreaterole",
    "nobypassrls",
    "noreplication",
)
ROLE_MIGRATIONS = {
    "po_api": "20261107192923_api_role.sql",
    "po_worker": "20261209102052_worker_role.sql",
}
# Role memberships each role may get from a migration: po_api SETs authenticated (never
# INHERIT, pgTAP 05); po_worker is a member of no role (ADR 0013).
ROLE_GRANTS = {"po_api": ["grant authenticated to po_api"], "po_worker": []}


def _sql(path: Path) -> str:
    """The file without `--` comments (no migration has `--` inside a string literal)."""
    return re.sub(r"--[^\n]*", "", path.read_text(encoding="utf-8"))


def _create_role_attributes(sql: str, role: str) -> list[tuple[str, ...]]:
    """The attribute list of every `create role <role> ...` statement (password dropped)."""
    found: list[tuple[str, ...]] = []
    for match in re.finditer(
        rf"\bcreate\s+role\s+{role}\b(.*?);", sql, flags=re.IGNORECASE | re.DOTALL
    ):
        body = re.sub(r"\bpassword\s+'[^']*'", " ", match.group(1), flags=re.IGNORECASE)
        found.append(tuple(word.lower() for word in body.split()))
    return found


@pytest.mark.parametrize("role", sorted(ROLE_MIGRATIONS))
def test_the_migration_creates_the_role_with_exactly_the_safe_attributes(role: str) -> None:
    sql = _sql(MIGRATIONS / ROLE_MIGRATIONS[role])
    assert _create_role_attributes(sql, role) == [EXPECTED]


@pytest.mark.parametrize("role", sorted(ROLE_MIGRATIONS))
def test_roles_sql_creates_the_role_with_the_same_attributes(role: str) -> None:
    sql = _sql(ROLES_SQL)
    assert _create_role_attributes(sql, role) == [EXPECTED]


@pytest.mark.parametrize("role", sorted(ROLE_MIGRATIONS))
def test_no_later_migration_alters_the_role_attributes(role: str) -> None:
    # `alter role <role> set ...` (settings) is fine; any other ALTER ROLE would change
    # attributes pgTAP checks only against roles.sql's role.
    altering = re.compile(rf"\balter\s+role\s+{role}\s+(?!set\b)(\w+)", re.IGNORECASE)
    offenders = [
        f"{path.name}: {match.group(0)}"
        for path in sorted(MIGRATIONS.glob("*.sql"))
        for match in altering.finditer(_sql(path))
    ]
    assert offenders == []


@pytest.mark.parametrize("role", sorted(ROLE_MIGRATIONS))
def test_migrations_grant_the_role_no_membership_but_the_expected(role: str) -> None:
    # Membership is pinned by pgTAP too; this also covers a grant pgTAP can't see because
    # it was made conditionally (e.g. only when the role didn't exist yet).
    # A privilege grant always has `on <object>`; a role grant (`grant authenticated to
    # po_worker`) never does.
    granting = re.compile(rf"\bgrant\s+[\w\s,]+?\s+to\s+{role}\b", re.IGNORECASE)
    found = [
        " ".join(match.group(0).lower().split())
        for path in sorted(MIGRATIONS.glob("*.sql"))
        for match in granting.finditer(_sql(path))
        if not re.search(r"\son\s", match.group(0), re.IGNORECASE)
    ]
    assert found == ROLE_GRANTS[role]
