"""The worker's org scope per transaction (ADR 0013 "Org scoping per transaction", D4).

Every po_worker policy matches `org_id` against the transaction-local setting
po.worker_org_id; unset or empty matches nothing. This helper is the only place in `app/`
that sets it (a test enforces that), so po_api code never does. It is Python, not a SQL
function, so po_worker's EXECUTE stays exactly private.claim_job.

The setting guards against a forgotten `org_id` filter in our SQL, not against a
compromised worker: the worker's queries still filter by org_id explicitly.
"""

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

ORG_SETTING = "po.worker_org_id"
# The third argument `true` makes it transaction-local: gone at commit or rollback.
_SET_ORG = text("select pg_catalog.set_config('po.worker_org_id', :org, true)")
# The transaction and session state a hook must not change (`queue._run_extra`'s
# backstop, `sec` PR 14 M-1): the xid, the org scope and "no SET ROLE", as one text.
SESSION_STATE = text(
    "select pg_catalog.pg_current_xact_id()::text"
    " || '/' || coalesce(pg_catalog.current_setting('po.worker_org_id', true), '')"
    " || '/' || (current_user = session_user)::text"
)


async def scoped_to_org(conn: AsyncConnection | AsyncSession, org_id: UUID) -> None:
    """Scopes the caller's open transaction to `org_id`; call it first in the transaction."""
    if not isinstance(org_id, UUID):
        raise TypeError("org_id must be a UUID")
    if not conn.in_transaction():
        raise RuntimeError("scoped_to_org needs an open transaction")
    await conn.execute(_SET_ORG, {"org": str(org_id)})
