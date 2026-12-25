"""Test doubles (unit tests, CI, e2e). None of them can make a network call.

- `FakeLLMClient`: scripted responses, records the requests it got.
- `ReplayLLMClient`: answers from cassettes keyed by the request fingerprint; a miss is
  an error (`llm_replay_miss`), never a live call.
- `RecordingLLMClient`: wraps a real client and writes a cassette per call (evals
  `--live --record` only). A cassette holds the model's output, usage, model, latency
  and the provider request id: never request headers, the key or the prompt. The output
  is document data, so it can't write without a guard (`before_write`, required; the
  eval runner passes `evals.recordings.check_recordable`, Follow-up M1-REC).
"""

import json
import os
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel

from app.llm.client import LLMClient, build_result
from app.llm.errors import LLMError
from app.llm.types import LLMResult, StructuredRequest

CASSETTE_VERSION: Final = 1
# Far above any answer (max output tokens are a few tens of thousands); checked before
# a cassette is read.
MAX_CASSETTE_BYTES: Final = 2 * 1024 * 1024
_CASSETTE_KEYS: Final = frozenset(
    {
        "cassette_version",
        "fingerprint",
        "prompt_version",
        "schema_version",
        "provider",
        "model",
        "raw_output",
        "stop_reason",
        "provider_request_id",
        "latency_ms",
        "input_tokens",
        "output_tokens",
    }
)


@dataclass(frozen=True, slots=True)
class FakeResponse:
    raw_output: str | None
    stop_reason: str | None = "end_turn"
    input_tokens: int = 0
    output_tokens: int = 0
    model: str | None = None  # defaults to the request's model
    # The SDK's transport retries a live call would report (budget tests); never recorded.
    retries_taken: int = 0


class FakeLLMClient:
    provider = "fake"

    def __init__(self, responses: Iterable[FakeResponse | LLMError] = ()) -> None:
        self._responses: deque[FakeResponse | LLMError] = deque(responses)
        self.requests: list[StructuredRequest[Any]] = []

    def add(self, response: FakeResponse | LLMError) -> None:
        self._responses.append(response)

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        self.requests.append(request)
        if not self._responses:
            raise AssertionError("FakeLLMClient: no scripted response left")
        response = self._responses.popleft()
        if isinstance(response, LLMError):
            raise response
        return build_result(
            request,
            provider=self.provider,
            model=response.model or request.model,
            raw_output=response.raw_output,
            stop_reason=response.stop_reason,
            provider_request_id=None,
            latency_ms=0,
            input_tokens=response.input_tokens,
            output_tokens=response.output_tokens,
            retries_taken=response.retries_taken,
        )


def cassette_path(directory: Path, request: StructuredRequest[Any]) -> Path:
    return directory / f"{request.fingerprint()}.json"


def to_cassette(request: StructuredRequest[Any], result: LLMResult[Any]) -> dict[str, Any]:
    return {
        "cassette_version": CASSETTE_VERSION,
        "fingerprint": request.fingerprint(),
        "prompt_version": request.prompt_version,
        "schema_version": request.schema_version,
        "provider": result.provider,
        "model": result.model,
        "raw_output": result.raw_output,
        "stop_reason": result.stop_reason,
        "provider_request_id": result.provider_request_id,
        "latency_ms": result.latency_ms,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
    }


_STR_KEYS: Final = ("fingerprint", "prompt_version", "schema_version", "provider", "model")
_OPTIONAL_STR_KEYS: Final = ("raw_output", "stop_reason", "provider_request_id")
_INT_KEYS: Final = ("cassette_version", "latency_ms", "input_tokens", "output_tokens")


class TooLargeError(Exception):
    """A file is over the read cap (fixed text only)."""


def read_capped(path: Path, limit: int) -> bytes:
    """At most `limit` bytes of `path`, read once: no size check that a later write can
    outrun (`sec` delta L). Raises `TooLargeError` above the cap, `OSError` as `open`."""
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise TooLargeError("file over the read cap")
    return data


def _read_in_place(path: Path, directory: Path) -> bytes | None:
    """The cassette's bytes if it is a plain, single-linked file directly in `directory`
    and at most `MAX_CASSETTE_BYTES`, else None. Never raises: a file that vanishes or
    can't be opened is a miss, never a traceback with its path (`sec` delta L).

    The file is opened first, then checked through its open handle: not a hard link
    (`st_nlink` 1, `sec` delta L) and still the file the path names (same inode as the
    path's own `lstat`, so a swap to a symlink after the check is refused).
    """
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.resolve().parent != directory.resolve():
            return None
        with path.open("rb") as file:
            opened = os.fstat(file.fileno())
            named = os.lstat(path)
            if opened.st_nlink != 1 or (opened.st_ino, opened.st_dev) != (
                named.st_ino,
                named.st_dev,
            ):
                return None
            data = file.read(MAX_CASSETTE_BYTES + 1)
    except OSError:
        return None
    return None if len(data) > MAX_CASSETTE_BYTES else data


def _load_cassette(data: bytes) -> dict[str, Any] | None:
    """The cassette if it has exactly the expected keys and types, else None.

    Never raises with the file's content: a JSONDecodeError would carry the whole
    document (`sec` L4).
    """
    try:
        cassette = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    if not isinstance(cassette, dict) or set(cassette) != _CASSETTE_KEYS:
        return None
    ok = (
        all(isinstance(cassette[key], str) for key in _STR_KEYS)
        and all(
            cassette[key] is None or isinstance(cassette[key], str) for key in _OPTIONAL_STR_KEYS
        )
        and all(type(cassette[key]) is int and cassette[key] >= 0 for key in _INT_KEYS)
    )
    return cassette if ok else None


class ReplayLLMClient:
    provider = "replay"

    def __init__(self, directory: Path) -> None:
        self._directory = directory

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        path = cassette_path(self._directory, request)
        try:
            present = path.is_file() or path.is_symlink()
        except OSError:
            present = False
        if not present:
            raise LLMError("llm_replay_miss")
        data = _read_in_place(path, self._directory)
        if data is None:
            # A link, a hard link, a file out of the case folder, one no answer could be,
            # or one that vanished (`sec` L, delta L): never parsed, a miss.
            raise LLMError("llm_replay_miss", detail="cassette is not a plain file in place")
        cassette = _load_cassette(data)
        if (
            cassette is None
            or cassette["cassette_version"] != CASSETTE_VERSION
            or cassette["fingerprint"] != request.fingerprint()
        ):
            # A hand-edited, malformed or foreign file is a miss, not a result (`sec` L4).
            raise LLMError("llm_replay_miss", detail="cassette does not match the request")
        # Parsing, cost and the log line are recomputed exactly as for a live call.
        return build_result(
            request,
            provider=cassette["provider"],
            model=cassette["model"],
            raw_output=cassette["raw_output"],
            stop_reason=cassette["stop_reason"],
            provider_request_id=cassette["provider_request_id"],
            latency_ms=cassette["latency_ms"],
            input_tokens=cassette["input_tokens"],
            output_tokens=cassette["output_tokens"],
        )


class RecordingLLMClient:
    """Writes one cassette per call, only where `before_write` allows (M1 PR 8, D4).

    `before_write(path)` is required (no default): it gets the exact cassette path and
    raises to refuse. Per call: the inner call; the guard; `mkdir`; the guard again (the
    folder now exists, so link checks see it); then an exclusive create (`open(..., "x")`),
    which never overwrites a file and never follows a link planted at the path. A refusal
    raises before `mkdir`, so a refused cassette leaves no file and no folder.
    """

    def __init__(
        self, inner: LLMClient, directory: Path, *, before_write: Callable[[Path], None]
    ) -> None:
        self._inner = inner
        self._directory = directory
        self._before_write = before_write
        self.provider = inner.provider

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        result = await self._inner.extract(request)
        path = cassette_path(self._directory, request)
        cassette = json.dumps(to_cassette(request, result), indent=2, ensure_ascii=False) + "\n"
        self._before_write(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._before_write(path)
        with path.open("x", encoding="utf-8", newline="\n") as file:
            file.write(cassette)
        return result
