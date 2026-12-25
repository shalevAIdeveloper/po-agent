"""Storage error helpers fail closed on odd bodies (`sec` PR 14 I-3)."""

import httpx
import pytest

from app import storage_errors
from app.storage_errors import ERROR_BODY_LIMIT, error_body, real_status


async def test_a_body_too_deep_to_parse_is_not_json_rather_than_a_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Within ERROR_BODY_LIMIT, CPython 3.12 parses the deepest valid nesting; the guard is
    # for a parser or limit that recurses sooner.
    def too_deep(_data: bytes) -> object:
        raise RecursionError

    monkeypatch.setattr(storage_errors.json, "loads", too_deep)
    assert await error_body(httpx.Response(400, content=b"[[]]")) is None


async def test_the_deepest_body_within_the_limit_still_parses() -> None:
    depth = ERROR_BODY_LIMIT // 2
    body = b"[" * depth + b"]" * depth
    assert await error_body(httpx.Response(400, content=body)) is not None


@pytest.mark.parametrize("raw", ["²", "٣", "4²", "", "12a"])
def test_a_non_ascii_or_non_numeric_status_code_stays_400(raw: str) -> None:
    assert real_status(400, {"statusCode": raw, "error": "x"}) == (400, "x")


def test_an_ascii_status_code_is_read() -> None:
    assert real_status(400, {"statusCode": "409", "error": "Duplicate"}) == (409, "Duplicate")
