import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.llm.client import LLMClient
from app.llm.errors import LLMError
from app.llm.fake import (
    _CASSETTE_KEYS,
    CASSETTE_VERSION,
    FakeLLMClient,
    FakeResponse,
    RecordingLLMClient,
    ReplayLLMClient,
    cassette_path,
    to_cassette,
)
from tests.llm.helpers import (
    API_KEY,
    PO_TEXT,
    SYSTEM,
    VALID_OUTPUT,
    Answer,
    adapter,
    make_request,
    ok_response,
)


def _allow(_path: Path) -> None:
    """A guard that allows every write (the eval runner passes the real one)."""


def _recorder(inner: LLMClient, directory: Path) -> RecordingLLMClient:
    return RecordingLLMClient(inner, directory, before_write=_allow)


async def test_fake_returns_scripted_responses_and_records_requests() -> None:
    fake = FakeLLMClient([FakeResponse(VALID_OUTPUT, input_tokens=100, output_tokens=10)])
    request = make_request()

    result = await fake.extract(request)

    assert result.parsed == Answer(kind="po", score=0.9)
    assert result.provider == "fake"
    assert fake.requests == [request]


async def test_fake_raises_scripted_errors_and_runs_dry() -> None:
    fake = FakeLLMClient([LLMError("llm_timeout")])

    with pytest.raises(LLMError, match="llm_timeout"):
        await fake.extract(make_request())
    with pytest.raises(AssertionError, match="no scripted response"):
        await fake.extract(make_request())


async def test_replay_miss_is_an_error_never_a_live_call(tmp_path: Path) -> None:
    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(make_request())
    assert raised.value.code == "llm_replay_miss"


async def test_record_then_replay_gives_the_same_result(tmp_path: Path) -> None:
    request = make_request()
    live = adapter(lambda _r: ok_response(request_id="req_rec"))

    recorded = await _recorder(live, tmp_path).extract(request)
    replayed = await ReplayLLMClient(tmp_path).extract(request)

    assert replayed.parsed == recorded.parsed
    assert replayed.cost_usd == recorded.cost_usd
    assert replayed.provider_request_id == "req_rec"
    assert (replayed.input_tokens, replayed.output_tokens) == (1000, 200)


async def test_cassette_has_no_key_headers_or_prompt(tmp_path: Path) -> None:
    request = make_request()
    live = adapter(lambda _r: ok_response())

    await _recorder(live, tmp_path).extract(request)

    text = cassette_path(tmp_path, request).read_text(encoding="utf-8")
    for leaked in (API_KEY, "Bearer", "authorization", "anthropic-version", SYSTEM, PO_TEXT):
        assert leaked not in text
    assert json.loads(text)["raw_output"] == VALID_OUTPUT


async def test_replay_of_a_different_request_misses(tmp_path: Path) -> None:
    live = adapter(lambda _r: ok_response())
    await _recorder(live, tmp_path).extract(make_request())

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(make_request(prompt_version="extract_po/v2"))
    assert raised.value.code == "llm_replay_miss"


@pytest.mark.parametrize(
    "corrupt",
    [
        lambda c: "{not json " + PO_TEXT,
        lambda c: json.dumps(c | {"latency_ms": "12"}),
        lambda c: json.dumps(c | {"input_tokens": -1}),
        lambda c: json.dumps(c | {"input_tokens": True}),
        lambda c: json.dumps(c | {"raw_output": {"kind": "po"}}),
        lambda c: json.dumps([c]),
    ],
)
async def test_malformed_cassette_is_a_miss_without_its_content(
    tmp_path: Path, corrupt: Callable[[dict[str, Any]], str]
) -> None:
    # `sec` L4: never a crash that carries the file's content.
    request = make_request()
    await _recorder(adapter(lambda _r: ok_response()), tmp_path).extract(request)
    path = cassette_path(tmp_path, request)
    path.write_text(corrupt(json.loads(path.read_text(encoding="utf-8"))), encoding="utf-8")

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(request)
    assert raised.value.code == "llm_replay_miss"
    assert PO_TEXT not in str(raised.value)
    assert raised.value.__cause__ is None


async def test_tampered_cassette_misses(tmp_path: Path) -> None:
    request = make_request()
    await _recorder(adapter(lambda _r: ok_response()), tmp_path).extract(request)
    path = cassette_path(tmp_path, request)
    cassette = json.loads(path.read_text(encoding="utf-8"))
    cassette["extra"] = "smuggled"
    path.write_text(json.dumps(cassette), encoding="utf-8")

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(request)
    assert raised.value.code == "llm_replay_miss"


async def test_an_oversized_cassette_is_a_miss_read_once_up_to_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request()
    await _recorder(adapter(lambda _r: ok_response()), tmp_path).extract(request)
    size = cassette_path(tmp_path, request).stat().st_size
    from app.llm import fake

    monkeypatch.setattr(fake, "MAX_CASSETTE_BYTES", size - 1)
    # One capped read through the open handle: no separate size check a writer could
    # outrun, and never a whole-file read (`sec` delta L).
    monkeypatch.setattr(Path, "read_text", lambda *_a, **_k: pytest.fail("whole-file read"))
    monkeypatch.setattr(Path, "read_bytes", lambda *_a, **_k: pytest.fail("whole-file read"))

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(request)
    assert raised.value.code == "llm_replay_miss"
    monkeypatch.setattr(fake, "MAX_CASSETTE_BYTES", size)
    assert (await ReplayLLMClient(tmp_path).extract(request)).outcome == "ok"


def test_read_capped_reads_at_most_the_cap_plus_one(tmp_path: Path) -> None:
    from app.llm import fake

    path = tmp_path / "f.json"
    path.write_bytes(b"x" * 10)
    assert fake.read_capped(path, 10) == b"x" * 10
    with pytest.raises(fake.TooLargeError):
        fake.read_capped(path, 9)


async def test_a_hard_linked_cassette_is_a_miss(tmp_path: Path) -> None:
    request = make_request()
    await _recorder(adapter(lambda _r: ok_response()), tmp_path).extract(request)
    path = cassette_path(tmp_path, request)
    try:
        os.link(path, tmp_path / "twin.json")
    except OSError:
        pytest.skip("this file system has no hard links")

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(request)
    assert raised.value.code == "llm_replay_miss"
    (tmp_path / "twin.json").unlink()
    assert (await ReplayLLMClient(tmp_path).extract(request)).outcome == "ok"


@pytest.mark.parametrize("where", ["open", "lstat", "fstat"])
async def test_a_cassette_that_vanishes_is_a_miss_without_its_path(
    where: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = make_request()
    folder = tmp_path / "SECRET-CUSTOMER-FOLDER"
    await _recorder(adapter(lambda _r: ok_response()), folder).extract(request)

    def gone(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError(2, "gone", str(folder))

    from app.llm import fake

    if where == "open":
        monkeypatch.setattr(Path, "open", gone)
    else:
        # Only fake.py's view of `os`: the event loop and pytest keep the real one.
        class _Os:
            def __getattr__(self, name: str) -> object:
                return gone if name == where else getattr(os, name)

        monkeypatch.setattr(fake, "os", _Os())

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(folder).extract(request)
    assert raised.value.code == "llm_replay_miss"
    assert "SECRET-CUSTOMER-FOLDER" not in str(raised.value)
    assert raised.value.__cause__ is None


async def test_a_symlinked_cassette_is_a_miss(tmp_path: Path) -> None:
    request = make_request()
    elsewhere = tmp_path / "elsewhere"
    await _recorder(adapter(lambda _r: ok_response()), elsewhere).extract(request)
    folder = tmp_path / "case"
    folder.mkdir()
    try:
        cassette_path(folder, request).symlink_to(cassette_path(elsewhere, request))
    except OSError:
        pytest.skip("this account cannot create symlinks")

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(folder).extract(request)
    assert raised.value.code == "llm_replay_miss"


async def test_a_cassette_swapped_after_it_was_opened_is_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The path now names another file (e.g. a symlink put in place after the checks):
    # its lstat no longer matches the open handle, so the bytes are never used.
    request = make_request()
    await _recorder(adapter(lambda _r: ok_response()), tmp_path).extract(request)
    other = tmp_path / "other.bin"
    other.write_bytes(b"x")
    from app.llm import fake

    class _Os:
        def __getattr__(self, name: str) -> object:
            if name == "lstat":
                return lambda _path: os.lstat(other)
            return getattr(os, name)

    monkeypatch.setattr(fake, "os", _Os())

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(request)
    assert raised.value.code == "llm_replay_miss"


# --- the write guard (M1-REC, M1 PR 8 T2) ---------------------------------------------------


class _RefusedError(Exception):
    pass


async def test_the_guard_gets_the_exact_cassette_path_before_and_after_mkdir(
    tmp_path: Path,
) -> None:
    request = make_request()
    folder = tmp_path / "recordings" / "case"
    seen: list[tuple[Path, bool, bool]] = []

    def guard(path: Path) -> None:
        seen.append((path, path.parent.is_dir(), path.exists()))

    await RecordingLLMClient(adapter(lambda _r: ok_response()), folder, before_write=guard).extract(
        request
    )

    path = cassette_path(folder, request)
    # Once before the folder exists, once after mkdir, both before the file is written.
    assert seen == [(path, False, False), (path, True, False)]
    assert path.is_file()


def test_the_guard_is_a_required_keyword_argument() -> None:
    import inspect

    parameter = inspect.signature(RecordingLLMClient).parameters["before_write"]
    assert parameter.kind is inspect.Parameter.KEYWORD_ONLY
    assert parameter.default is inspect.Parameter.empty
    with pytest.raises(TypeError):
        RecordingLLMClient(FakeLLMClient(), Path("x"))  # type: ignore[call-arg]


@pytest.mark.parametrize("refuse_on", [1, 2])
async def test_a_refused_write_leaves_no_file_and_no_folder(refuse_on: int, tmp_path: Path) -> None:
    request = make_request()
    folder = tmp_path / "recordings" / "case"
    calls = 0

    def guard(_path: Path) -> None:
        nonlocal calls
        calls += 1
        if calls == refuse_on:
            raise _RefusedError

    with pytest.raises(_RefusedError):
        await RecordingLLMClient(
            adapter(lambda _r: ok_response()), folder, before_write=guard
        ).extract(request)

    assert not cassette_path(folder, request).exists()
    if refuse_on == 1:
        # Refused before mkdir: not even the parent folders exist.
        assert not (tmp_path / "recordings").exists()
    else:
        assert os.listdir(folder) == []


async def test_an_existing_cassette_is_never_overwritten(tmp_path: Path) -> None:
    request = make_request()
    path = cassette_path(tmp_path, request)
    path.write_text("ORIGINAL", encoding="utf-8")

    with pytest.raises(FileExistsError):
        await _recorder(adapter(lambda _r: ok_response()), tmp_path).extract(request)

    assert path.read_text(encoding="utf-8") == "ORIGINAL"
    assert os.listdir(tmp_path) == [path.name]


@pytest.mark.parametrize("dangling", [False, True])
async def test_a_link_planted_at_the_cassette_path_is_never_followed(
    dangling: bool, tmp_path: Path
) -> None:
    request = make_request()
    folder = tmp_path / "case"
    folder.mkdir()
    target = tmp_path / "target.json"
    if not dangling:
        target.write_text("TARGET", encoding="utf-8")
    try:
        cassette_path(folder, request).symlink_to(target)
    except OSError:
        pytest.skip("this account cannot create symlinks")

    # Even with a guard that allows everything, the exclusive create refuses the link.
    with pytest.raises(FileExistsError):
        await _recorder(adapter(lambda _r: ok_response()), folder).extract(request)

    if dangling:
        assert not target.exists()
    else:
        assert target.read_text(encoding="utf-8") == "TARGET"


async def test_a_failed_inner_call_writes_nothing_and_skips_the_guard(tmp_path: Path) -> None:
    def guard(_path: Path) -> None:
        pytest.fail("the guard runs only for a result to write")

    client = RecordingLLMClient(
        FakeLLMClient([LLMError("llm_auth")]), tmp_path / "case", before_write=guard
    )
    with pytest.raises(LLMError):
        await client.extract(make_request())
    assert not (tmp_path / "case").exists()


# ----- transport retries are not part of a cassette (M1-LIVE-RETRIES, Q-PR9-2) -----

# The cassette v1 format, pinned: `retries_taken` describes one run's transport, not the
# model's answer, so it is never recorded.
CASSETTE_V1_KEYS = frozenset(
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


async def test_fake_passes_retries_taken_through() -> None:
    fake = FakeLLMClient([FakeResponse(VALID_OUTPUT), FakeResponse(VALID_OUTPUT, retries_taken=2)])

    assert (await fake.extract(make_request())).retries_taken == 0
    assert (await fake.extract(make_request())).retries_taken == 2


def test_the_cassette_format_is_unchanged() -> None:
    assert CASSETTE_VERSION == 1
    assert _CASSETTE_KEYS == CASSETTE_V1_KEYS


async def test_a_retried_result_writes_the_same_cassette_keys_and_replays_as_zero(
    tmp_path: Path,
) -> None:
    request = make_request()
    retried = await FakeLLMClient([FakeResponse(VALID_OUTPUT, retries_taken=2)]).extract(request)

    assert set(to_cassette(request, retried)) == CASSETTE_V1_KEYS

    await _recorder(FakeLLMClient([FakeResponse(VALID_OUTPUT, retries_taken=2)]), tmp_path).extract(
        request
    )
    written = json.loads(cassette_path(tmp_path, request).read_text(encoding="utf-8"))
    assert set(written) == CASSETTE_V1_KEYS

    replayed = await ReplayLLMClient(tmp_path).extract(request)
    assert replayed.retries_taken == 0
    assert replayed.parsed == retried.parsed


async def test_a_cassette_carrying_retries_taken_is_a_miss(tmp_path: Path) -> None:
    request = make_request()
    await _recorder(FakeLLMClient([FakeResponse(VALID_OUTPUT)]), tmp_path).extract(request)
    path = cassette_path(tmp_path, request)
    path.write_text(
        json.dumps(json.loads(path.read_text(encoding="utf-8")) | {"retries_taken": 1}),
        encoding="utf-8",
    )

    with pytest.raises(LLMError) as raised:
        await ReplayLLMClient(tmp_path).extract(request)
    assert raised.value.code == "llm_replay_miss"
