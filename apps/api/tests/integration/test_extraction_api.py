"""GET /documents/{id}/extraction on the real stack, under RLS (M1 PR 14 criterion 12).

Upload (PR 13 API) → one worker tick (FakeLLMClient) → read through the API as members of
the org and as an outsider. Costs stay with admins: `llm_calls` read with each user's own
JWT through the Data API (OD23).
"""

import httpx
import pytest

from app.extraction.schema import PurchaseOrderExtraction
from app.llm.fake import FakeResponse
from tests.integration.storage_support import user_headers
from tests.integration.test_extract_integration import PO_ANSWER, PO_SOURCE, Stack, _ok
from tests.integration.test_upload_api import get

pytestmark = pytest.mark.integration

FORBIDDEN = {"raw_output", "cost_usd", "input_tokens", "output_tokens", "parse_path"}


async def test_upload_extract_then_read_end_to_end(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    await stack.run([_ok(PO_ANSWER)])
    world = stack.world

    response = await get(stack.api, world.uploader, world.org_a, f"/documents/{doc}/extraction")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "succeeded" and body["error_message"] is None
    PurchaseOrderExtraction.model_validate(body["parsed"])
    assert not FORBIDDEN & set(body)
    assert "validation_errors" not in body and "prompt_sha256" not in body
    document = await get(stack.api, world.uploader, world.org_a, f"/documents/{doc}")
    assert document.json()["status"] == "extracted"
    assert document.json()["error_message"] is None

    # Another reviewer of the same org reads it too (any member role).
    other = await get(stack.api, world.other, world.org_a, f"/documents/{doc}/extraction")
    assert other.status_code == 200 and other.json()["id"] == body["id"]


async def test_another_org_never_sees_it(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    await stack.run([_ok(PO_ANSWER)])
    world = stack.world

    as_own_org = await get(stack.api, world.outsider, world.org_b, f"/documents/{doc}/extraction")
    as_their_org = await get(stack.api, world.outsider, world.org_a, f"/documents/{doc}/extraction")

    assert as_own_org.status_code == 404
    assert as_own_org.json() == {"detail": "document_not_found"}
    assert as_their_org.status_code == 404  # not a member of org A


async def test_another_members_pending_document_is_404(stack: Stack) -> None:
    world = stack.world
    path = await world.register(world.org_a, world.other)
    doc = path.split("/")[1]

    response = await get(stack.api, world.uploader, world.org_a, f"/documents/{doc}/extraction")

    assert response.status_code == 404
    assert response.json() == {"detail": "document_not_found"}


async def test_a_document_without_extraction_is_404_extraction_not_found(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)  # received, no run yet
    world = stack.world

    response = await get(stack.api, world.uploader, world.org_a, f"/documents/{doc}/extraction")

    assert response.status_code == 404
    assert response.json() == {"detail": "extraction_not_found"}


async def test_the_succeeded_extraction_wins_over_a_newer_failed_one(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    bad = FakeResponse(raw_output='{"not": "a po"}')
    await stack.run([bad, bad])
    world = stack.world
    failed = await get(stack.api, world.uploader, world.org_a, f"/documents/{doc}/extraction")
    assert failed.json()["status"] == "failed"
    assert failed.json()["error_code"] == "schema_validation_failed"
    assert failed.json()["error_message"]
    await stack.execute(
        "select private.admin_rerun_document($1, 'integration test', 'rerun after a fix')", doc
    )
    await stack.run([_ok(PO_ANSWER)])

    latest = await get(stack.api, world.uploader, world.org_a, f"/documents/{doc}/extraction")

    assert latest.json()["status"] == "succeeded"
    assert latest.json()["id"] != failed.json()["id"]


async def test_costs_are_readable_by_admins_only(stack: Stack) -> None:
    doc = await stack.upload(PO_SOURCE)
    await stack.run([_ok(PO_ANSWER)])
    world = stack.world
    extraction_id = str((await stack.extractions(doc))[0]["id"])

    async def llm_calls(user: object) -> httpx.Response:
        async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
            return await client.get(
                "/rest/v1/llm_calls",
                params={"select": "cost_usd,reserve_usd", "extraction_id": f"eq.{extraction_id}"},
                headers=user_headers(world, user),  # type: ignore[arg-type]
            )

    as_reviewer = await llm_calls(world.uploader)
    assert as_reviewer.status_code == 200 and as_reviewer.json() == []

    await stack.execute(
        "update public.memberships set role = 'admin' where org_id = $1 and user_id = $2",
        world.org_a,
        world.uploader.id,
    )
    as_admin = await llm_calls(world.uploader)
    assert as_admin.status_code == 200
    (row,) = as_admin.json()
    assert row["cost_usd"] is not None and row["reserve_usd"] is not None
