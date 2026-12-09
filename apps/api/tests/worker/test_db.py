"""The one place that sets po.worker_org_id (ADR 0013 "Org scoping per transaction", D4)."""

from pathlib import Path
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.worker.db import ORG_SETTING, scoped_to_org

APP = Path(__file__).resolve().parents[2] / "app"
ORG = UUID("feed0000-0000-4000-8000-0000000000a0")


def test_only_the_helper_mentions_the_setting() -> None:
    # po_api code must never set it; any other worker code must go through the helper.
    found = sorted(
        path.relative_to(APP).as_posix()
        for path in APP.rglob("*.py")
        if "po.worker_org_id" in path.read_text("utf-8")
    )
    assert found == ["worker/db.py"]
    assert ORG_SETTING == "po.worker_org_id"


class FakeConnection:
    def __init__(self, *, in_transaction: bool) -> None:
        self._in_transaction = in_transaction
        self.executed: list[tuple[str, dict[str, Any]]] = []

    def in_transaction(self) -> bool:
        return self._in_transaction

    async def execute(self, statement: Any, params: dict[str, Any]) -> None:
        self.executed.append((str(statement), params))


async def test_sets_the_org_transaction_local() -> None:
    conn = FakeConnection(in_transaction=True)

    await scoped_to_org(cast(AsyncConnection, conn), ORG)

    assert conn.executed == [
        (
            "select pg_catalog.set_config('po.worker_org_id', :org, true)",
            {"org": "feed0000-0000-4000-8000-0000000000a0"},
        )
    ]


async def test_refuses_outside_a_transaction() -> None:
    # A session-level setting would outlive the transaction; set_config(..., true) outside
    # one would be lost at once. Either way: refuse.
    conn = FakeConnection(in_transaction=False)

    with pytest.raises(RuntimeError, match="open transaction"):
        await scoped_to_org(cast(AsyncConnection, conn), ORG)

    assert conn.executed == []


async def test_refuses_anything_but_a_uuid() -> None:
    conn = FakeConnection(in_transaction=True)

    with pytest.raises(TypeError):
        await scoped_to_org(cast(AsyncConnection, conn), cast(UUID, str(ORG)))

    assert conn.executed == []
