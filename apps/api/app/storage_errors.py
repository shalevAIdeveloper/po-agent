"""Reading storage-api's error answers, shared by the API's and the worker's clients.

storage-api answers most errors as HTTP 400 with the real status in the body's
`statusCode`, a string (PR 13 P2, PR 14 P1). The body is read at most ERROR_BODY_LIMIT
bytes, parsed and dropped: it can echo the path or a message, so callers never log it or
put it in an exception; they keep only the status and storage's `error` name.
"""

import json
from typing import Final

import httpx

ERROR_BODY_LIMIT: Final = 4 * 1024


async def error_body(response: httpx.Response) -> object:
    """At most ERROR_BODY_LIMIT bytes of a streamed error body, parsed; None if not JSON."""
    buffer = bytearray()
    async for chunk in response.aiter_bytes():
        buffer += chunk
        if len(buffer) >= ERROR_BODY_LIMIT:
            break
    try:
        return json.loads(bytes(buffer[:ERROR_BODY_LIMIT]))
    except (ValueError, RecursionError):  # deep nesting too (`sec` PR 14 I-3)
        return None


def real_status(http_status: int, body: object) -> tuple[int, str | None]:
    """The status storage meant, and its `error` name. A 400 carries both in the body."""
    error = body.get("error") if isinstance(body, dict) else None
    error_name = error if isinstance(error, str) else None
    if http_status != 400:
        return http_status, error_name
    raw = body.get("statusCode") if isinstance(body, dict) else None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw, error_name
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():  # not "²"
        return int(raw), error_name
    return 400, error_name
