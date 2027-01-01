"""Every migration file must apply as one transaction (M2 PR 1; rollback plan of D1).

Supabase CLI 3.8.0 (`apps/cli/src/command-internal/migration-apply.ts`) sends a file's
statements as one extended-protocol batch with a single Sync, so PostgreSQL runs them in one
implicit transaction and a failure leaves nothing of the file (the history row is in the
same batch). Three things break that, and none may appear in `supabase/migrations`:
- a statement PostgreSQL refuses inside a transaction (`CREATE/DROP INDEX CONCURRENTLY`,
  `REINDEX ... CONCURRENTLY`, `VACUUM`, `ALTER SYSTEM`, `CLUSTER`): the CLI runs it on its
  own, splitting the file into several transactions; and the ones the CLI doesn't know
  (`CREATE/DROP DATABASE|TABLESPACE`, `CREATE/ALTER/DROP SUBSCRIPTION`, `REINDEX SYSTEM|
  DATABASE`), which commit at once when first in the batch;
- a top-level transaction-control statement (`BEGIN`, `START TRANSACTION`, `COMMIT`, `END`,
  `ABORT`, `ROLLBACK`, `PREPARE TRANSACTION`): the CLI then runs the statements one by one;
- the `-- pg-delta: transaction=false` header: statements run one by one, no transaction.
The CI `db` job's migrate contract test checks the batching itself with a failing file.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = sorted((ROOT / "supabase" / "migrations").glob("*.sql"))

_NON_TRANSACTIONAL = re.compile(
    r"^(?:CREATE\s+(?:UNIQUE\s+)?INDEX\s+CONCURRENTLY|DROP\s+INDEX\s+CONCURRENTLY"
    r"|REINDEX\b.*\bCONCURRENTLY|VACUUM\b|ALTER\s+SYSTEM\b|CLUSTER\b"
    # Not handled by the CLI: first in a batch they run and commit at once (PostgreSQL
    # pipeline docs), so a later failure in the file leaves them behind (sec L5).
    r"|(?:CREATE|DROP)\s+(?:DATABASE|TABLESPACE)\b|(?:CREATE|ALTER|DROP)\s+SUBSCRIPTION\b"
    r"|REINDEX\s+(?:\([^)]*\)\s*)?(?:SYSTEM|DATABASE)\b)",
    re.DOTALL,
)
_TRANSACTION_CONTROL = re.compile(
    r"^(?:BEGIN|START\s+TRANSACTION|COMMIT|END|ABORT|ROLLBACK(?!\s+(?:WORK\s+|TRANSACTION\s+)?TO\b)|PREPARE\s+TRANSACTION)\b"
)
_NO_TRANSACTION_HEADER = re.compile(r"--\s*pg-delta:\s*transaction\s*=\s*false", re.IGNORECASE)
_DOLLAR_TAG = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def top_level_statements(sql: str) -> list[str]:
    """Splits on `;` outside comments, quoted strings and dollar-quoted bodies."""
    statements: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(sql):
        ch = sql[i]
        if sql.startswith("--", i):
            end = sql.find("\n", i)
            i = len(sql) if end == -1 else end
            continue
        if sql.startswith("/*", i):
            end = sql.find("*/", i + 2)
            i = len(sql) if end == -1 else end + 2
            continue
        if ch == "'":
            end = i + 1
            while end < len(sql):
                if sql[end] == "'" and sql.startswith("''", end):
                    end += 2
                    continue
                if sql[end] == "'":
                    break
                end += 1
            current.append(sql[i : end + 1])
            i = end + 1
            continue
        tag = _DOLLAR_TAG.match(sql, i)
        if tag:
            end = sql.find(tag.group(0), tag.end())
            end = len(sql) if end == -1 else end + len(tag.group(0))
            current.append(sql[i:end])
            i = end
            continue
        if ch == ";":
            statements.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
        i += 1
    statements.append("".join(current).strip())
    return [s for s in statements if s]


def breaks_the_transaction(sql: str) -> list[str]:
    problems = []
    if _NO_TRANSACTION_HEADER.search(sql):
        problems.append("pg-delta transaction=false header")
    for statement in top_level_statements(sql):
        upper = statement.upper()
        if _NON_TRANSACTIONAL.match(upper) or _TRANSACTION_CONTROL.match(upper):
            problems.append(statement.split("\n", 1)[0][:80])
    return problems


def test_there_are_migrations() -> None:
    assert len(MIGRATIONS) >= 17


@pytest.mark.parametrize("path", MIGRATIONS, ids=lambda p: p.name)
def test_migration_applies_as_one_transaction(path: Path) -> None:
    assert breaks_the_transaction(path.read_text(encoding="utf-8")) == []


@pytest.mark.parametrize(
    "sql",
    [
        "create index concurrently i on t (a);",
        "create unique index  concurrently i on t (a);",
        "drop index concurrently i;",
        "reindex (verbose) table t concurrently;",
        "vacuum t;",
        "alter system set work_mem = '1MB';",
        "cluster t using i;",
        "create database d;",
        "drop database d;",
        "create tablespace s location '/x';",
        "drop tablespace s;",
        "create subscription s connection 'x' publication p;",
        "alter subscription s refresh publication;",
        "drop subscription s;",
        "reindex system postgres;",
        "reindex (verbose) database postgres;",
        "begin;\ncreate table t (a int);\ncommit;",
        "start transaction;",
        "create table t (a int);\nend;",
        "rollback;",
        "abort;",
        "prepare transaction 'x';",
        "-- pg-delta: transaction=false\ncreate table t (a int);",
        "/* c */ commit;",
        "create table t (a int); -- x\nCOMMIT;",
    ],
)
def test_detector_catches_each_breaking_form(sql: str) -> None:
    assert breaks_the_transaction(sql) != []


@pytest.mark.parametrize(
    "sql",
    [
        # plpgsql bodies have their own begin/end; comments and strings may say anything.
        "create function f() returns void language plpgsql as $$\nbegin\n  null;\nend;\n$$;",
        "create function f() returns void language plpgsql as $body$ begin perform 1; end; $body$;",
        "do $$ begin raise notice 'commit;'; end $$;",
        "-- vacuum later\ncomment on table t is 'begin; commit; vacuum';",
        "/* create index concurrently */ create index i on t (a);",
        "create table t (ended boolean, cluster_id int);",
        "select 'it''s; commit';",
        "do $a1$ begin perform 1; end $a1$;",
        "savepoint s;\nrollback to savepoint s;\nrelease savepoint s;",
    ],
)
def test_detector_accepts_transactional_sql(sql: str) -> None:
    assert breaks_the_transaction(sql) == []
