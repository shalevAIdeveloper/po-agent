"""HTTP-level upload, read and list (M1 PR 13 T7, plan D7): the real routes, the real SQL
layer over a fake transaction runner, the real storage client over a mock transport."""

import json
from collections.abc import AsyncIterator, Callable
from uuid import UUID

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.services import orgs as orgs_service
from app.services.documents import SqlDocumentsDb
from app.services.orgs import Membership
from app.storage import StorageClient
from app.uploads import UPLOAD_CONCURRENCY
from tests.auth.keys import StaticKeys, claims, make_es256_key, sign
from tests.documents.test_service import (
    DOC,
    ORG,
    PDF,
    USER,
    FakeRow,
    FakeSession,
    Transactions,
    db_error,
    document_row,
)
from tests.documents.test_uploads import BOUNDARY, body, part

KEY = make_es256_key()
OTHER_ORG = UUID("44444444-4444-4444-8444-444444444444")
UPLOAD_HEADERS = {"Content-Type": f"multipart/form-data; boundary={BOUNDARY}"}
INTERNAL = {"detail": "internal_error"}

StorageHandler = Callable[[httpx.Request], httpx.Response]


def ok_storage(_request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={})


class Api:
    """One app per test, with its fakes reachable for assertions."""

    def __init__(
        self,
        *,
        register: FakeRow | None = None,
        doc: FakeRow | None = None,
        error: Exception | None = None,
        storage: StorageHandler | None = ok_storage,
        role: str = "owner",
        member: bool = True,
        daily_limit: int | None = None,
    ) -> None:
        self.session = FakeSession(
            register
            or FakeRow(document_id=DOC, duplicate=False, status="awaiting_upload", error_code=None),
            FakeRow(status="received", error_code=None),
            doc if doc is not None else document_row(),
        )
        self.transactions = Transactions(self.session, error)  # type: ignore[arg-type]
        self.storage_calls: list[httpx.Request] = []
        self.memberships = [Membership(org_id=ORG, role=role)] if member else []  # type: ignore[arg-type]

        def handler(request: httpx.Request) -> httpx.Response:
            self.storage_calls.append(request)
            assert storage is not None
            return storage(request)

        settings = Settings(
            _env_file=None,
            supabase_url="http://supabase.test",
            extraction_daily_limit_per_org=daily_limit,
        )
        self.app = create_app(
            settings,
            jwks=StaticKeys.of(KEY),
            storage=StorageClient.create(
                "http://supabase.test",
                publishable_key="sb_publishable_test",
                transport=httpx.MockTransport(handler),
            )
            if storage is not None
            else None,
            documents_db=SqlDocumentsDb(run=self.transactions),
        )
        if storage is None:
            self.app.state.storage = None

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://api.test"
        )


@pytest.fixture(autouse=True)
def _memberships(monkeypatch: pytest.MonkeyPatch) -> None:
    async def list_memberships(_user: object) -> list[Membership]:
        return _current["memberships"]

    monkeypatch.setattr(orgs_service, "list_memberships", list_memberships)


_current: dict[str, list[Membership]] = {"memberships": []}


def auth() -> dict[str, str]:
    return {"Authorization": f"Bearer {sign(KEY, claims(USER))}", "X-Org-Id": str(ORG)}


async def post(
    api: Api, content: bytes | AsyncIterator[bytes] = b"", **headers: str
) -> httpx.Response:
    _current["memberships"] = api.memberships
    raw = content or body(part(PDF))
    async with api.client() as client:
        return await client.post(
            "/documents", content=raw, headers={**auth(), **UPLOAD_HEADERS, **headers}
        )


# --- auth and membership ------------------------------------------------------------------


async def test_no_token_is_401() -> None:
    api = Api()
    async with api.client() as client:
        response = await client.post("/documents", content=body(part(PDF)), headers=UPLOAD_HEADERS)
    assert response.status_code == 401
    assert api.transactions.count == 0 and api.storage_calls == []


async def test_non_member_is_404_without_reading_the_body() -> None:
    consumed = 0

    async def stream() -> AsyncIterator[bytes]:
        nonlocal consumed
        for chunk in (body(part(PDF)),):
            consumed += 1
            yield chunk

    api = Api(member=False)
    response = await post(api, stream())
    assert response.status_code == 404
    assert consumed == 0
    assert api.transactions.count == 0


@pytest.mark.parametrize("role", ["owner", "admin", "reviewer"])
async def test_reviewer_admin_owner_may_upload(role: str) -> None:
    api = Api(role=role)
    response = await post(api)
    assert response.status_code == 201
    payload = response.json()
    assert payload["id"] == str(DOC) and payload["duplicate"] is False
    assert payload["status"] == "received"
    for hidden in ("sha256", "storage_path", "uploaded_by", "sender_email"):
        assert hidden not in payload
    (upload,) = api.storage_calls
    assert upload.headers["x-upsert"] == "false"
    assert upload.url.path == f"/storage/v1/object/documents/{ORG}/{DOC}/original"


# --- outcomes -----------------------------------------------------------------------------


async def test_duplicate_is_200_with_the_existing_document() -> None:
    api = Api(
        register=FakeRow(document_id=DOC, duplicate=True, status="extracted", error_code=None),
        doc=document_row("extracted"),
    )
    response = await post(api)
    assert response.status_code == 200
    assert response.json()["duplicate"] is True and response.json()["status"] == "extracted"
    assert api.storage_calls == []


async def test_upload_in_progress_is_409_with_no_id() -> None:
    api = Api(
        register=FakeRow(document_id=DOC, duplicate=True, status="awaiting_upload", error_code=None)
    )
    response = await post(api)
    assert response.status_code == 409
    assert response.json() == {"detail": "upload_in_progress"}
    assert str(DOC) not in response.text


async def test_daily_cap_is_429_with_retry_after_to_utc_midnight() -> None:
    api = Api(error=db_error("P0429"))
    response = await post(api)
    assert response.status_code == 429
    assert response.json() == {"detail": "daily_limit_reached"}
    assert 1 <= int(response.headers["Retry-After"]) <= 86400


@pytest.mark.parametrize("sqlstate", ["55000", "42501", "23505", "P0425"])
async def test_native_sqlstate_is_generic_500(sqlstate: str) -> None:
    response = await post(Api(error=db_error(sqlstate)))
    assert response.status_code == 500
    assert response.json() == INTERNAL


async def test_storage_error_body_status_is_mapped() -> None:
    def refused(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, content=json.dumps({"statusCode": "429"}).encode())

    response = await post(Api(storage=refused))
    assert response.status_code == 503
    assert response.json() == {"detail": "storage_unavailable"}
    assert "Retry-After" in response.headers


async def test_storage_not_configured_is_500() -> None:
    response = await post(Api(storage=None))
    assert response.status_code == 500 and response.json() == INTERNAL


async def test_declared_length_over_cap_is_413() -> None:
    api = Api()
    response = await post(api, body(part(PDF)), **{"Content-Length": str(30 * 1024 * 1024)})
    assert response.status_code == 413
    assert response.json() == {"detail": "file_too_large"}
    assert api.transactions.count == 0


async def test_wrong_magic_bytes_is_415_and_registers_nothing() -> None:
    api = Api()
    response = await post(api, body(part(b"GIF89a" + b"\x00" * 64)))
    assert response.status_code == 415
    assert response.json() == {"detail": "unsupported_type"}
    assert api.transactions.count == 0 and api.storage_calls == []


async def test_concurrency_limit_is_503_busy() -> None:
    api = Api()
    slots = api.app.state.upload_slots
    held = [slots.hold(UUID(int=n)) for n in range(UPLOAD_CONCURRENCY)]
    for slot in held:
        await slot.__aenter__()
    response = await post(api)
    for slot in held:
        await slot.__aexit__(None, None, None)
    assert response.status_code == 503
    assert response.json() == {"detail": "busy"} and "Retry-After" in response.headers


# --- read and list ------------------------------------------------------------------------


async def test_get_document() -> None:
    api = Api()
    _current["memberships"] = api.memberships
    async with api.client() as client:
        response = await client.get(f"/documents/{DOC}", headers=auth())
    assert response.status_code == 200 and response.json()["id"] == str(DOC)


async def test_get_document_not_visible_is_404() -> None:
    api = Api()
    api.session.doc = None
    _current["memberships"] = api.memberships
    async with api.client() as client:
        response = await client.get(f"/documents/{DOC}", headers=auth())
    assert response.status_code == 404
    assert response.json() == {"detail": "document_not_found"}


async def test_get_document_of_other_org_is_404() -> None:
    api = Api()
    _current["memberships"] = api.memberships
    headers = {**auth(), "X-Org-Id": str(OTHER_ORG)}
    async with api.client() as client:
        response = await client.get(f"/documents/{DOC}", headers=headers)
    assert response.status_code == 404
    assert api.transactions.count == 0


@pytest.mark.parametrize(("limit", "status"), [(0, 422), (1, 200), (100, 200), (101, 422)])
async def test_list_limit_bounds(limit: int, status: int) -> None:
    api = Api()
    _current["memberships"] = api.memberships
    async with api.client() as client:
        response = await client.get(f"/documents?limit={limit}", headers=auth())
    assert response.status_code == status
    if status == 200:
        assert response.json()["documents"][0]["id"] == str(DOC)
        assert api.session.sent[-1][1] == {"org_id": ORG, "limit": limit}


async def test_the_configured_daily_limit_reaches_register_document() -> None:
    # Mutant round (T10): the route passes the setting, not a constant.
    api = Api(daily_limit=7)
    response = await post(api)
    assert response.status_code == 201
    limits = [params.get("daily_limit") for _sql, params in api.session.sent]
    assert 7 in limits
