"""check_api_role against the local stack's po_api and po_worker.

INTEGRATION_API_DATABASE_URL and INTEGRATION_WORKER_DATABASE_URL (ci.yml `db` job).
"""

import pytest

from tests.integration_support import require_env
from tools import check_api_role as tool

pytestmark = pytest.mark.integration


async def test_local_po_api_passes_every_check() -> None:
    target = tool.parse_target(require_env("INTEGRATION_API_DATABASE_URL"))

    results = {r.name: r for r in await tool.run_checks(target)}

    failing = {name: r.detail for name, r in results.items() if r.status == "FAIL"}
    assert failing == {}
    assert results["no access of its own"].status == "PASS"
    assert results["member of authenticated only (SET, not INHERIT)"].status == "PASS"
    assert results["switch to authenticated (RLS applies)"].status == "PASS"
    assert results["role timeouts"].status == "PASS"
    assert results["local password rejected"].status == "SKIP"
    assert results["TEMP privilege (A4)"].status == "INFO"


async def test_local_po_worker_passes_every_check_of_its_profile() -> None:
    target = tool.parse_target(require_env("INTEGRATION_WORKER_DATABASE_URL"), role="po_worker")

    results = {r.name: r for r in await tool.run_checks(target)}

    failing = {name: r.detail for name, r in results.items() if r.status == "FAIL"}
    assert failing == {}
    statuses = {name: r.status for name, r in results.items()}
    assert statuses == {
        "login": "PASS",
        "current user": "PASS",
        "PostgreSQL >= 16": "PASS",
        "login only: NOINHERIT, no super/bypassrls/createrole/createdb/replication": "PASS",
        "member of no role": "PASS",
        "no access to organizations": "PASS",
        "no access to memberships": "PASS",
        "no access to documents.original_filename": "PASS",
        "org setting unset at login": "PASS",
        "jobs: 0 rows without the org setting": "PASS",
        "documents: 0 rows without the org setting": "PASS",
        "extractions: 0 rows without the org setting": "PASS",
        "llm_calls: 0 rows without the org setting": "PASS",
        "EXECUTE in public/private: exactly private.claim_job (not called)": "PASS",
        "cannot switch to authenticated": "PASS",
        "role timeouts": "PASS",
        "TEMP privilege (A4)": "INFO",
        "local password rejected": "SKIP",
    }
