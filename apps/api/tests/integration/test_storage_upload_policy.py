"""The `documents` bucket and its INSERT policy against the real storage-api (M1 PR 10, P5).

Turns the owner's probe (plan `m1-pr10.md`, T1-T10) into a regression test: real GoTrue
users, uploads with their own JWT exactly as PR 13's API will send them (`x-upsert: false`),
and the two signed-URL uploads the bucket row itself must refuse (owner decision on
Q-PR10-4: a signed upload skips RLS, so only the bucket's limits apply).

Storage answers errors as HTTP 400 with the real status in the body's `statusCode`. Bodies
are never logged or put in an assertion message (they can echo the path; ADR 0014).

Needs `supabase start` with storage-api and the env vars of the ci.yml `db` job.
"""

import hashlib
from uuid import UUID

import httpx
import pytest

from app.extraction.inputs.limits import MAX_FILE_BYTES
from tests.integration.storage_support import (
    BUCKET,
    PDF,
    User,
    World,
    confirm_as,
    object_bytes,
    storage_status,
    stored_object,
    upload,
    user_headers,
)

pytestmark = pytest.mark.integration


async def _signed_upload(
    world: World, user: User, path: str, body: bytes, content_type: str
) -> tuple[int, int]:
    """(status of signing, status of the upload through the signed URL)."""
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=120) as client:
        signed = await client.post(
            f"/storage/v1/object/upload/sign/{BUCKET}/{path}",
            headers={
                "Authorization": f"Bearer {user.token}",
                "apikey": world.env.publishable_key,
            },
        )
        if signed.status_code != 200:
            return storage_status(signed), 0
        uploaded = await client.put(
            f"/storage/v1{signed.json()['url']}",
            headers={"apikey": world.env.publishable_key, "Content-Type": content_type},
            content=body,
        )
    return 200, storage_status(uploaded)


async def test_a_plain_upload_to_the_own_pending_path_passes_once(world: World) -> None:
    path = await world.register(world.org_a, world.uploader)

    assert await upload(world, world.uploader, path) == 200
    # PR 13's resume signal (T5); an upsert is refused (T6).
    assert await upload(world, world.uploader, path) == 409
    assert await upload(world, world.uploader, path, upsert=True) == 403

    stored = await stored_object(world, path)
    assert stored is not None
    assert stored["owner_id"] == str(world.uploader.id)
    metadata = stored["metadata"]
    assert '"size"' in metadata  # written by completeUpload, read by confirm_upload (F4)
    assert '"mimetype": "application/pdf"' in metadata


async def test_an_upsert_to_a_new_path_is_refused(world: World) -> None:
    path = await world.register(world.org_a, world.uploader)

    assert await upload(world, world.uploader, path, upsert=True) == 403  # T7
    assert await stored_object(world, path) is None


async def test_a_mime_type_outside_the_bucket_list_is_refused(world: World) -> None:
    path = await world.register(world.org_a, world.uploader)

    assert await upload(world, world.uploader, path, content_type="image/gif") == 415  # T8
    assert await stored_object(world, path) is None


async def test_nobody_else_can_upload_into_a_pending_path(world: World) -> None:
    mine = await world.register(world.org_a, world.uploader)
    in_b = await world.register(world.org_b, world.outsider)

    # Another reviewer of the same org (sec N1), and an upload into another org's prefix.
    assert await upload(world, world.other, mine) == 403
    assert await upload(world, world.uploader, in_b) == 403
    assert await stored_object(world, mine) is None
    assert await stored_object(world, in_b) is None


async def test_signed_url_uploads_are_bounded_by_the_bucket_row(world: World) -> None:
    oversize = await world.register(world.org_a, world.uploader)
    wrong_type = await world.register(world.org_a, world.uploader)

    # Signing passes the INSERT policy; the upload itself then skips RLS (F5), so these
    # two refusals come from the bucket's file_size_limit and allowed_mime_types.
    signed, uploaded = await _signed_upload(
        world, world.uploader, oversize, b"\0" * (MAX_FILE_BYTES + 1), "application/pdf"
    )
    assert (signed, uploaded) == (200, 413)
    signed, uploaded = await _signed_upload(world, world.uploader, wrong_type, PDF, "image/gif")
    assert (signed, uploaded) == (200, 415)

    assert await stored_object(world, oversize) is None
    assert await stored_object(world, wrong_type) is None


async def test_another_member_cannot_sign_an_upload_into_a_pending_path(world: World) -> None:
    mine = await world.register(world.org_a, world.uploader)

    signed, _ = await _signed_upload(world, world.other, mine, PDF, "application/pdf")
    assert signed == 403


# --- the read-back policy (M1 PR 13, D1) and the owner's R2 condition (2026-12-14) --------
#
# SELECT is granted only for a direct authenticated GET of the uploader's own pending
# object (`storage.operation = 'storage.object.get_authenticated'`) and, since 16b, its
# authenticated info (`object.get_authenticated_info`): the hosted Smart CDN turns the GET
# into that info request first, and refused it the read-back failed (16b step 7). Probe P1
# ran the same policy without the operation clause: signing, sign-many, list, info, HEAD and
# copy passed, a URL signed while pending kept downloading after confirm, and an upsert onto
# a new path returned 200. Each test below fails on that policy (info aside, now allowed).


async def _call(
    world: World, user: User, method: str, url: str, json_body: object = None
) -> httpx.Response:
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
        return await client.request(method, url, headers=user_headers(world, user), json=json_body)


async def _read(world: World, user: User, path: str) -> httpx.Response:
    return await _call(world, user, "GET", f"/storage/v1/object/authenticated/{BUCKET}/{path}")


async def _info(world: World, user: User, path: str) -> httpx.Response:
    """What the hosted Smart CDN asks storage-api before an authenticated download."""
    return await _call(world, user, "GET", f"/storage/v1/object/info/authenticated/{BUCKET}/{path}")


async def _pending_with_object(world: World) -> tuple[UUID, str]:
    document_id, path = await world.register_bytes(world.org_a, world.uploader, PDF)
    assert await upload(world, world.uploader, path) == 200
    return document_id, path


async def _end(world: World, document_id: UUID, outcome: str) -> None:
    sha = hashlib.sha256(PDF).hexdigest() if outcome == "received" else "0" * 64
    assert await confirm_as(world, world.uploader, document_id, sha) == outcome


async def test_uploader_reads_own_pending_object_only(world: World) -> None:
    _document_id, path = await _pending_with_object(world)

    mine = await _read(world, world.uploader, path)
    assert mine.status_code == 200 and mine.content == PDF
    for stranger in (world.other, world.outsider):
        assert storage_status(await _read(world, stranger, path)) in (400, 403, 404)
        assert storage_status(await _info(world, stranger, path)) in (400, 403, 404)


async def test_uploader_info_then_read_own_pending_object(world: World) -> None:
    """16b step 7: hosted, the CDN sends the info request first; refused, the read-back
    answered 404 and the API's resume 409 `upload_incomplete`. Without a CDN (here) the
    same two calls must pass, and the API's read-back URL (with its cache nonce) too."""
    _document_id, path = await _pending_with_object(world)

    info = await _info(world, world.uploader, path)
    assert info.status_code == 200, storage_status(info)
    assert info.json()["size"] == len(PDF)  # metadata only, never the bytes
    assert PDF not in info.content
    got = await _read(world, world.uploader, path)
    assert got.status_code == 200 and got.content == PDF
    nonce = await _call(
        world,
        world.uploader,
        "GET",
        f"/storage/v1/object/authenticated/{BUCKET}/{path}?cacheNonce=0123abcd",
    )
    assert nonce.status_code == 200 and nonce.content == PDF


async def test_head_on_the_info_url_is_the_info_operation(world: World) -> None:
    """`sec` L3: storage-api exposes a HEAD for every GET route, so HEAD on the info URL runs
    as `object.get_authenticated_info` too: headers only, for the uploader only, and only
    while pending (HEAD on `/object/authenticated` stays refused)."""
    document_id, path = await _pending_with_object(world)
    url = f"/storage/v1/object/info/authenticated/{BUCKET}/{path}"

    mine = await _call(world, world.uploader, "HEAD", url)
    assert mine.status_code == 200 and mine.content == b""
    # A HEAD error has no body; the secret-key control rules out a malformed request.
    assert await _as_service(world, "HEAD", url) == 200
    for stranger in (world.other, world.outsider):
        assert (await _call(world, stranger, "HEAD", url)).status_code in (400, *REFUSED)
    await _end(world, document_id, "received")
    assert (await _call(world, world.uploader, "HEAD", url)).status_code in (400, *REFUSED)


async def test_info_without_a_valid_jwt_reads_nothing(world: World) -> None:
    """`GET /object/info/<bucket>/*` shares the info operation and accepts an invalid
    JWT (`allowInvalidJwt`): it must fall back to anon, which the policy never admits."""
    _document_id, path = await _pending_with_object(world)
    url = f"/storage/v1/object/info/{BUCKET}/{path}"
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
        for headers in (
            {"apikey": world.env.publishable_key},
            {"apikey": world.env.publishable_key, "Authorization": "Bearer not-a-jwt"},
        ):
            response = await client.get(url, headers=headers)
            assert storage_status(response) in (400, 401, 403, 404)
            assert PDF not in response.content


@pytest.mark.parametrize("outcome", ["received", "failed"])
async def test_no_read_after_confirm(world: World, outcome: str) -> None:
    document_id, path = await _pending_with_object(world)
    await _end(world, document_id, outcome)

    assert storage_status(await _read(world, world.uploader, path)) in (400, 403, 404)
    assert storage_status(await _info(world, world.uploader, path)) in (400, 403, 404)
    for stranger in (world.other, world.outsider):
        assert storage_status(await _info(world, stranger, path)) in (400, 403, 404)


# A policy refusal: storage-api answers 400 with statusCode 403, or 404 when RLS hides the
# row. A malformed request (400) or a storage failure (5xx) is not a refusal, so each test
# also runs the same request with the secret key as a positive control (`sec` T11 L-3).
REFUSED = (403, 404)


async def _as_service(world: World, method: str, url: str, json_body: object = None) -> int:
    key = world.env.secret_key
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
        response = await client.request(
            method,
            url,
            headers={"apikey": key, "Authorization": f"Bearer {key}"},
            json=json_body,
        )
    return storage_status(response)


async def _sign(world: World, user: User, path: str, expires_in: int) -> httpx.Response:
    return await _call(
        world, user, "POST", f"/storage/v1/object/sign/{BUCKET}/{path}", {"expiresIn": expires_in}
    )


@pytest.mark.parametrize("outcome", ["received", "failed"])
async def test_pending_signed_download_url_cannot_be_created_or_used(
    world: World, outcome: str
) -> None:
    document_id, path = await _pending_with_object(world)
    sign_url = f"/storage/v1/object/sign/{BUCKET}/{path}"
    assert await _as_service(world, "POST", sign_url, {"expiresIn": 60}) == 200  # control

    # While pending: no signed download URL can be minted, one at a time or in bulk.
    assert storage_status(await _sign(world, world.uploader, path, 315360000)) in REFUSED
    many = await _call(
        world,
        world.uploader,
        "POST",
        f"/storage/v1/object/sign/{BUCKET}",
        {"expiresIn": 315360000, "paths": [path]},
    )
    assert storage_status(many) in (200, *REFUSED)
    urls = many.json() if many.status_code == 200 else []
    assert not any(isinstance(item, dict) and item.get("signedURL") for item in urls)

    await _end(world, document_id, outcome)

    # After the end: still no URL, and no read either.
    assert storage_status(await _sign(world, world.uploader, path, 60)) in REFUSED
    assert storage_status(await _read(world, world.uploader, path)) in REFUSED


@pytest.mark.parametrize("target", ["new_path", "existing_object"])
async def test_upsert_refused_with_the_select_policy(world: World, target: str) -> None:
    if target == "new_path":
        path = await world.register(world.org_a, world.uploader)
    else:
        _document_id, path = await _pending_with_object(world)

    assert await upload(world, world.uploader, path, body=b"%PDF-1.4\nother", upsert=True) == 403
    stored = await stored_object(world, path)
    if target == "new_path":
        assert stored is None
    else:
        assert await object_bytes(world, path) == PDF


async def _sign_upload(world: World, user: User, path: str, upsert: bool) -> httpx.Response:
    async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
        return await client.post(
            f"/storage/v1/object/upload/sign/{BUCKET}/{path}",
            headers={**user_headers(world, user), "x-upsert": "true" if upsert else "false"},
        )


@pytest.mark.parametrize("stage", ["new_path", "existing_object", "after_confirm"])
async def test_signed_upload_url_with_upsert_is_refused(world: World, stage: str) -> None:
    """`sec` T11 M-2: a signed upload writes as superuser with the upsert flag from its
    token, so an upsert URL would let the uploader overwrite the object after confirm."""
    if stage == "new_path":
        path = await world.register(world.org_a, world.uploader)
    else:
        document_id, path = await _pending_with_object(world)
        if stage == "after_confirm":
            await _end(world, document_id, "received")

    if stage == "new_path":
        # Positive control: the same route signs a plain upload for the uploader, so a
        # refusal below is the upsert being refused, not a wrong route (`sec` fix pass).
        control = await _sign_upload(world, world.uploader, path, upsert=False)
        assert control.status_code == 200, storage_status(control)

    signed = await _sign_upload(world, world.uploader, path, upsert=True)
    if signed.status_code == 200:
        # Signing passed: the write itself must still not replace or create anything.
        async with httpx.AsyncClient(base_url=world.env.supabase_url, timeout=60) as client:
            await client.put(
                f"/storage/v1{signed.json()['url']}",
                headers={
                    "apikey": world.env.publishable_key,
                    "Content-Type": "application/pdf",
                    "x-upsert": "true",
                },
                content=b"%PDF-1.4\nreplaced",
            )
    # The bytes first, so a wrongly signed URL also shows whether the overwrite happened.
    if stage == "new_path":
        assert await stored_object(world, path) is None
    else:
        assert await object_bytes(world, path) == PDF
    assert storage_status(signed) in REFUSED


async def test_list_head_copy_refused_info_allowed_for_pending_object(world: World) -> None:
    _document_id, path = await _pending_with_object(world)
    target = await world.register(world.org_a, world.uploader)
    prefix = path.rsplit("/", 1)[0] + "/"
    name = path.rsplit("/", 1)[1]

    for url, body in (
        (f"/storage/v1/object/list/{BUCKET}", {"prefix": prefix}),
        (f"/storage/v1/object/list-v2/{BUCKET}", {"prefix": prefix}),
    ):
        control = await _as_service(world, "POST", url, body)
        assert control == 200, url
        listed = await _call(world, world.uploader, "POST", url, body)
        assert storage_status(listed) in (200, *REFUSED), url
        assert name not in (listed.text if listed.status_code == 200 else ""), url

    # Info is the Smart CDN's first request (16b): allowed to the uploader, metadata only.
    info_url = f"/storage/v1/object/info/authenticated/{BUCKET}/{path}"
    assert await _as_service(world, "GET", info_url) == 200
    assert storage_status(await _call(world, world.uploader, "GET", info_url)) == 200

    head_url = f"/storage/v1/object/authenticated/{BUCKET}/{path}"
    assert await _as_service(world, "HEAD", head_url) == 200
    head = await _call(world, world.uploader, "HEAD", head_url)
    # A HEAD error has no body, so its 400 can't be told from a malformed request; the
    # secret-key control above on the same URL rules that out.
    assert head.status_code in (400, *REFUSED)

    copy = await _call(
        world,
        world.uploader,
        "POST",
        "/storage/v1/object/copy",
        {"bucketId": BUCKET, "sourceKey": path, "destinationKey": target},
    )
    assert storage_status(copy) in REFUSED
    assert await stored_object(world, target) is None
    # Control, after the refusal and into another path: the same copy works with the key.
    control_target = await world.register(world.org_a, world.uploader)
    copy_body = {"bucketId": BUCKET, "sourceKey": path, "destinationKey": control_target}
    assert await _as_service(world, "POST", "/storage/v1/object/copy", copy_body) == 200
