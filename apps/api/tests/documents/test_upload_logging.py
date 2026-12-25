"""No filename, file content, hash, storage body or token in any log line (M1 PR 13 T7)."""

import hashlib
import json
from collections.abc import Callable, Iterator

import httpx
import pytest
import structlog

from app.logging import configure_logging

# `_memberships` is the autouse fixture that stubs the caller's memberships.
from tests.documents.test_routes import Api, _memberships, auth, post  # noqa: F401
from tests.documents.test_service import DOC, FakeRow, db_error, document_row
from tests.documents.test_uploads import body, part

FILENAME = b"canary-filename-7781.pdf"
TEXT = b"canary-text-3391"
FILE = b"%PDF-1.7\n" + TEXT + b"\n" + b"0" * 64
SHA = hashlib.sha256(FILE).hexdigest()
STORAGE_BODY = "canary-storage-body-5150"


def storage_error(status: str, error: str = "Error") -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":  # the read-back
            return httpx.Response(200, content=b"other bytes " + TEXT)
        content = json.dumps({"statusCode": status, "error": error, "message": STORAGE_BODY})
        return httpx.Response(400, content=content.encode())

    return handler


def mismatch_api() -> Api:
    api = Api(storage=storage_error("409", "Duplicate"))
    api.session.answers["confirm_upload"] = FakeRow(status="failed", error_code="upload_mismatch")
    return api


CASES: dict[str, tuple[Callable[[], Api], bytes, int]] = {
    "success": (Api, body(part(FILE, filename=FILENAME)), 201),
    "duplicate": (
        lambda: Api(
            register=FakeRow(document_id=DOC, duplicate=True, status="received", error_code=None),
            doc=document_row(),
        ),
        body(part(FILE, filename=FILENAME)),
        200,
    ),
    "in_progress": (
        lambda: Api(
            register=FakeRow(
                document_id=DOC, duplicate=True, status="awaiting_upload", error_code=None
            )
        ),
        body(part(FILE, filename=FILENAME)),
        409,
    ),
    "too_large": (Api, body(part(FILE + b"0" * (21 * 1024 * 1024), filename=FILENAME)), 413),
    "wrong_type": (Api, body(part(b"GIF89a" + TEXT, filename=FILENAME)), 415),
    "mismatch": (mismatch_api, body(part(FILE, filename=FILENAME)), 422),
    "db_500": (lambda: Api(error=db_error("55000")), body(part(FILE, filename=FILENAME)), 500),
    "storage_500": (
        lambda: Api(storage=storage_error("403")),
        body(part(FILE, filename=FILENAME)),
        500,
    ),
    "storage_503": (
        lambda: Api(storage=storage_error("503")),
        body(part(FILE, filename=FILENAME)),
        503,
    ),
}


@pytest.fixture(autouse=True)
def _logging_rebound_after_capsys() -> Iterator[None]:
    """create_app() binds the log handler to sys.stdout, which inside these tests is
    capsys's stream; pytest closes it after the test, and later tests (tests/evals) would
    then log into a closed file ("--- Logging error ---" on their stderr). Autouse
    fixtures are set up before capsys and torn down after it, so by then sys.stdout is
    pytest's own stream again."""
    yield
    configure_logging()


@pytest.mark.parametrize("case", sorted(CASES))
async def test_no_filename_sha_text_or_storage_body_in_logs(
    case: str, capsys: pytest.CaptureFixture[str]
) -> None:
    make_api, content, status = CASES[case]
    api = make_api()
    token = auth()["Authorization"].removeprefix("Bearer ")
    with structlog.testing.capture_logs() as logs:
        response = await post(api, content)
    assert response.status_code == status, response.text

    captured = capsys.readouterr()
    text = json.dumps(logs, default=str) + captured.out + captured.err + response.text
    canaries = [FILENAME.decode(), TEXT.decode(), SHA, STORAGE_BODY, token]
    assert [canary for canary in canaries if canary in text] == []
