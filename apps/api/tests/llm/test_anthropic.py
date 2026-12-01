import asyncio
import base64
import io
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import anthropic
import httpx2
import pytest
from pydantic import BaseModel, SecretStr, ValidationError

from app.extraction.column_mapping import ColumnMapping
from app.extraction.schema import PurchaseOrderExtraction
from app.llm.errors import LLMError
from app.llm.fake import RecordingLLMClient
from app.llm.providers import anthropic as adapter_module
from app.llm.providers.anthropic import (
    BASE_URL,
    REFUSED_ENV_VARS,
    AnthropicLLMClient,
    provider_schema,
)
from app.llm.types import ImagePart, TextPart
from app.logging import configure_logging
from tests.llm.helpers import (
    API_KEY,
    PO_TEXT,
    SYSTEM,
    VALID_OUTPUT,
    Answer,
    adapter,
    body_of,
    make_request,
    message_body,
    ok_response,
)

# ----- request shape -----


async def test_request_is_schema_constrained_without_tools_or_sampling() -> None:
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok_response()

    image = ImagePart(data=b"\x89PNG-bytes", media_type="image/png")
    await adapter(handler).extract(make_request(content=(TextPart(PO_TEXT), image)))

    [request] = seen
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    body = body_of(request)
    assert body["model"] == "claude-sonnet-5-5"
    assert body["max_tokens"] == 1000
    assert body["system"] == SYSTEM
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"] == {
        "type": "json_schema",
        "schema": provider_schema(Answer),
    }
    # Document content only in the user turn; no tools, no sampling, no thinking override.
    for absent in ("tools", "tool_choice", "temperature", "top_p", "top_k", "thinking"):
        assert absent not in body
    [message] = body["messages"]
    assert message["role"] == "user"
    text_block, image_block = message["content"]
    assert text_block == {"type": "text", "text": PO_TEXT}
    assert image_block["source"] == {
        "type": "base64",
        "media_type": "image/png",
        "data": base64.standard_b64encode(b"\x89PNG-bytes").decode(),
    }


async def test_explicit_key_wins_over_sdk_env_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-from-env-must-not-be-used")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-from-env-must-not-be-used")
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok_response()

    await adapter(handler).extract(make_request())

    [request] = seen
    # SDK 2.x sends the key as a bearer credential; only ours, never the env's.
    assert request.headers.get_list("authorization") == [f"Bearer {API_KEY}"]
    assert "from-env" not in str(request.headers.raw)


@pytest.mark.parametrize("name", REFUSED_ENV_VARS)
def test_env_vars_that_redirect_or_log_requests_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, "https://attacker.example")

    with pytest.raises(LLMError) as raised:
        adapter(lambda _r: ok_response())

    assert raised.value.code == "llm_config"
    assert name in str(raised.value)
    assert "attacker.example" not in str(raised.value)


def test_empty_key_is_refused() -> None:
    with pytest.raises(LLMError) as raised:
        adapter(lambda _r: ok_response(), api_key="   ")
    assert raised.value.code == "llm_config"


# ----- results -----


async def test_valid_output_is_parsed_with_usage_cost_and_request_id() -> None:
    result = await adapter(lambda _r: ok_response(request_id="req_abc")).extract(make_request())

    assert result.outcome == "ok"
    assert result.parsed == Answer(kind="po", score=0.9)
    assert result.raw_output == VALID_OUTPUT  # thinking blocks are skipped
    assert result.provider == "anthropic"
    assert result.model == "claude-sonnet-5-5"
    assert result.provider_request_id == "req_abc"
    assert (result.input_tokens, result.output_tokens) == (1000, 200)
    # 1000 * $2/M + 200 * $10/M
    assert result.cost_usd == Decimal("0.004000")
    assert result.latency_ms >= 0


async def test_invalid_output_is_a_result_with_sanitized_errors() -> None:
    bad = json.dumps({"kind": PO_TEXT, "score": 7, "smuggled": PO_TEXT})
    result = await adapter(lambda _r: ok_response(message_body(bad))).extract(make_request())

    assert result.outcome == "invalid_output"
    assert result.parsed is None
    assert result.cost_usd is not None  # the call was billed
    paths = {issue.path for issue in result.validation_errors}
    assert paths == {"kind", "score", "smuggled"}
    assert PO_TEXT not in repr(result.validation_errors)


@pytest.mark.parametrize(
    ("stop_reason", "outcome"),
    [
        ("refusal", "refusal"),
        ("max_tokens", "truncated"),
        ("model_context_window_exceeded", "truncated"),
    ],
)
async def test_refusal_and_truncation_are_never_parsed(stop_reason: str, outcome: str) -> None:
    body = message_body(VALID_OUTPUT, stop_reason=stop_reason)
    result = await adapter(lambda _r: ok_response(body)).extract(make_request())

    assert result.outcome == outcome
    assert result.parsed is None
    assert result.stop_reason == stop_reason


async def test_unknown_model_has_no_cost() -> None:
    body = message_body(model="claude-unknown-9")
    request = make_request(model="claude-unknown-9")
    result = await adapter(lambda _r: ok_response(body)).extract(request)

    assert result.outcome == "ok"
    assert result.cost_usd is None


async def test_dated_model_id_in_the_reply_is_priced_by_the_requested_model() -> None:
    # `sec` L1: a dated id must not blind cost accounting.
    body = message_body(model="claude-sonnet-5-5-20261101")
    result = await adapter(lambda _r: ok_response(body)).extract(make_request())

    assert result.model == "claude-sonnet-5-5-20261101"
    assert result.cost_usd == Decimal("0.004000")


async def test_other_sdk_errors_map_to_a_code_without_sdk_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = adapter(lambda _r: ok_response())

    async def boom(**_kwargs: object) -> None:
        raise anthropic.AnthropicError(PO_TEXT)

    monkeypatch.setattr(client._client.messages.with_raw_response, "create", boom)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())

    assert raised.value.code == "llm_provider_error"
    assert PO_TEXT not in str(raised.value)
    assert raised.value.__suppress_context__


def test_default_http_client_uses_no_proxy_or_ca_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `sec` L10 (+ delta): the SDK builds proxy mounts from env whatever trust_env says.
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://interceptor.example:8080")
    client = AnthropicLLMClient(api_key=SecretStr(API_KEY), timeout_seconds=600, max_retries=0)
    http = client._client._client

    assert http.trust_env is False
    assert all(transport is None for transport in http._mounts.values())
    assert http._transport_for_url(httpx2.URL(BASE_URL)) is http._transport


def test_deadline_is_one_attempt_plus_slack_and_the_sdk_never_times_out_first() -> None:
    # `sec` M1: a timed-out (likely billed) attempt is never repeated.
    client = adapter(lambda _r: ok_response(), timeout_seconds=600, max_retries=2)
    assert client.deadline_seconds == 600 + adapter_module.DEADLINE_SLACK_SECONDS
    sdk_timeout = client._client.timeout
    assert isinstance(sdk_timeout, float)
    assert sdk_timeout > client.deadline_seconds


async def test_a_reply_that_never_comes_is_sent_once_even_with_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `sec` M1 delta: with max_retries=2 the SDK must not re-send a timed-out request.
    monkeypatch.setattr(adapter_module, "DEADLINE_SLACK_SECONDS", 0.0)
    calls: list[int] = []

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        await asyncio.sleep(5)
        return ok_response()

    client = adapter(handler, timeout_seconds=0.1, max_retries=2)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())

    assert raised.value.code == "llm_timeout"
    assert not raised.value.transient
    assert len(calls) == 1


async def test_deadline_while_waiting_on_retry_after_is_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `sec` delta 2: a long retry-after is transient (retry later), not a lost document.
    monkeypatch.setattr(adapter_module, "DEADLINE_SLACK_SECONDS", 0.0)

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(429, json={"type": "error"}, headers={"retry-after": "30"})

    client = adapter(handler, timeout_seconds=0.2, max_retries=2)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())

    assert raised.value.code == "llm_rate_limited"
    assert raised.value.transient


async def test_deadline_during_a_retry_still_in_flight_is_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `sec` delta 3: after a 429, a retry that is generating (maybe billed) when the
    # deadline hits must not be re-run by the job queue.
    monkeypatch.setattr(adapter_module, "DEADLINE_SLACK_SECONDS", 0.0)
    calls: list[int] = []

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx2.Response(429, json={"type": "error"}, headers={"retry-after-ms": "1"})
        await asyncio.sleep(5)
        return ok_response()

    client = adapter(handler, timeout_seconds=0.3, max_retries=2)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())

    assert len(calls) == 2
    assert raised.value.code == "llm_timeout"
    assert not raised.value.transient


class _StalledBody(httpx2.AsyncByteStream):
    """A 200 body whose bytes never finish arriving."""

    async def __aiter__(self) -> Any:
        yield b'{"id": "msg_'
        await asyncio.sleep(5)
        yield b'"}'


@pytest.mark.parametrize("first_status", [429, 529])
async def test_deadline_while_reading_a_200_body_is_a_timeout(
    monkeypatch: pytest.MonkeyPatch, first_status: int
) -> None:
    # `sec` delta 4: the 200 headers arrived (the reply was generated and billed) but the
    # deadline hit while reading the body; the earlier 429/5xx must not make it transient.
    monkeypatch.setattr(adapter_module, "DEADLINE_SLACK_SECONDS", 0.0)
    calls: list[int] = []

    def handler(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx2.Response(
                first_status, json={"type": "error"}, headers={"retry-after-ms": "1"}
            )
        return httpx2.Response(
            200, headers={"content-type": "application/json"}, stream=_StalledBody()
        )

    client = adapter(handler, timeout_seconds=0.3, max_retries=2)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())

    assert len(calls) == 2
    assert raised.value.code == "llm_timeout"
    assert not raised.value.transient


async def test_existing_event_hooks_on_an_injected_client_are_kept() -> None:
    called: list[str] = []

    async def on_request(_request: httpx2.Request) -> None:
        called.append("request")

    async def on_response(_response: httpx2.Response) -> None:
        called.append("response")

    http = httpx2.AsyncClient(
        transport=httpx2.MockTransport(lambda _r: ok_response()),
        event_hooks={"request": [on_request], "response": [on_response]},
    )
    client = AnthropicLLMClient(
        api_key=SecretStr(API_KEY), timeout_seconds=5, max_retries=0, http_client=http
    )

    await client.extract(make_request())
    assert called == ["request", "response"]


async def test_deadline_after_5xx_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter_module, "DEADLINE_SLACK_SECONDS", 0.0)

    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(529, json={"type": "error"}, headers={"retry-after": "30"})

    client = adapter(handler, timeout_seconds=0.2, max_retries=2)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())
    assert raised.value.code == "llm_unavailable"


async def test_timeout_is_not_transient() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    with pytest.raises(LLMError) as raised:
        await adapter(handler, max_retries=0).extract(make_request())
    assert not raised.value.transient


# ----- transport errors and retries -----


async def test_429_is_retried_honouring_retry_after() -> None:
    calls: list[int] = []

    def handler(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx2.Response(429, json={"type": "error"}, headers={"retry-after-ms": "1"})
        return ok_response()

    result = await adapter(handler, max_retries=2).extract(make_request())

    assert result.outcome == "ok"
    assert len(calls) == 2


async def test_429_after_all_retries_is_rate_limited() -> None:
    calls: list[int] = []

    def handler(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(429, json={"type": "error"}, headers={"retry-after-ms": "1"})

    with pytest.raises(LLMError) as raised:
        await adapter(handler, max_retries=2).extract(make_request())

    assert raised.value.code == "llm_rate_limited"
    assert raised.value.transient
    assert len(calls) == 3


async def test_400_is_not_retried_and_hides_the_provider_message() -> None:
    calls: list[int] = []
    error_body = {"type": "error", "error": {"type": "invalid_request_error", "message": PO_TEXT}}

    def handler(_request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        return httpx2.Response(400, json=error_body, headers={"request-id": "req_bad"})

    with pytest.raises(LLMError) as raised:
        await adapter(handler, max_retries=2).extract(make_request())

    error = raised.value
    assert len(calls) == 1
    assert error.code == "llm_bad_request"
    assert not error.transient
    assert error.status_code == 400
    assert error.provider_request_id == "req_bad"
    assert PO_TEXT not in str(error)
    assert error.__cause__ is None
    assert error.__suppress_context__


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "llm_auth"),
        (403, "llm_auth"),
        (413, "llm_bad_request"),
        (500, "llm_unavailable"),
        (529, "llm_unavailable"),
    ],
)
async def test_status_codes_map_to_stable_codes(status: int, code: str) -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(status, json={"type": "error"})

    with pytest.raises(LLMError) as raised:
        await adapter(handler, max_retries=0).extract(make_request())
    assert raised.value.code == code


async def test_transport_timeout_is_llm_timeout() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ReadTimeout("timed out", request=request)

    with pytest.raises(LLMError) as raised:
        await adapter(handler, max_retries=0).extract(make_request())
    assert raised.value.code == "llm_timeout"


async def test_connection_error_is_unavailable() -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(LLMError) as raised:
        await adapter(handler, max_retries=0).extract(make_request())
    assert raised.value.code == "llm_unavailable"


async def test_whole_call_is_bounded_by_a_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    # The SDK waits as long as `retry-after` says; the adapter's deadline still applies.
    monkeypatch.setattr(adapter_module, "DEADLINE_SLACK_SECONDS", 0.0)

    async def handler(_request: httpx2.Request) -> httpx2.Response:
        await asyncio.sleep(5)
        return ok_response()

    client = adapter(handler, timeout_seconds=0.05, max_retries=0)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())
    assert raised.value.code == "llm_timeout"


# ----- transport retries on the result (M1-LIVE-RETRIES) -----

_RETRY_NOW = {"retry-after-ms": "1"}  # the SDK's backoff shrunk, as above


def _error(status: int) -> httpx2.Response:
    return httpx2.Response(status, json={"type": "error"}, headers=_RETRY_NOW)


def _connection_lost(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("lost", request=request)


@pytest.fixture
def traces(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every `_CallTrace` an `extract()` creates, kept for a look after the call."""
    made: list[Any] = []
    real = adapter_module._CallTrace

    def make() -> Any:
        trace = real()
        made.append(trace)
        return trace

    monkeypatch.setattr(adapter_module, "_CallTrace", make)
    # A connection error has no retry-after: the SDK's own backoff, shrunk.
    monkeypatch.setattr(anthropic._base_client, "INITIAL_RETRY_DELAY", 0.001)
    return made


def _scripted(*first: Any) -> tuple[list[int], Any]:
    """A handler answering `first` in order (a status or a raising callable), then 200."""
    calls: list[int] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        calls.append(1)
        if len(calls) <= len(first):
            step = first[len(calls) - 1]
            return step(request) if callable(step) else _error(step)
        return ok_response(request_id="req_final")

    return calls, handler


async def test_an_unretried_call_has_no_retries(traces: list[Any]) -> None:
    calls, handler = _scripted()

    result = await adapter(handler, max_retries=2).extract(make_request())

    assert result.retries_taken == 0
    assert len(calls) == 1
    [trace] = traces
    assert trace.sent - 1 == 0


@pytest.mark.parametrize("first", [408, 409, 429, 500, 529, _connection_lost])
async def test_a_call_that_succeeds_on_a_retry_reports_it(first: Any, traces: list[Any]) -> None:
    calls, handler = _scripted(first)

    result = await adapter(handler, max_retries=2).extract(make_request())

    assert result.retries_taken == 1
    assert len(calls) == 2
    [trace] = traces
    assert result.retries_taken == trace.sent - 1
    # Everything else is the final attempt's, as without a retry.
    assert result.outcome == "ok"
    assert result.parsed == Answer(kind="po", score=0.9)
    assert result.provider_request_id == "req_final"
    assert (result.input_tokens, result.output_tokens) == (1000, 200)
    assert result.cost_usd == Decimal("0.004000")


async def test_two_retries_are_counted(traces: list[Any]) -> None:
    calls, handler = _scripted(529, _connection_lost)

    result = await adapter(handler, max_retries=2).extract(make_request())

    assert result.retries_taken == 2
    assert len(calls) == 3
    [trace] = traces
    assert result.retries_taken == trace.sent - 1
    assert result.provider_request_id == "req_final"


def _sdk_reports_retries(monkeypatch: pytest.MonkeyPatch, value: int) -> None:
    """Every raw response the SDK builds reports `value` retries, whatever it made."""
    real_init = anthropic.AsyncAPIResponse.__init__

    def init(self: Any, **kwargs: Any) -> None:
        real_init(self, **kwargs)
        self.retries_taken = value

    monkeypatch.setattr(anthropic.AsyncAPIResponse, "__init__", init)


async def test_the_adapters_own_send_count_is_a_floor_under_the_sdks_value(
    monkeypatch: pytest.MonkeyPatch, traces: list[Any]
) -> None:
    # `sec` L2 (PR 9a): an SDK reporting fewer retries than the requests the adapter saw
    # leave must not lower the live budget's charge.
    _sdk_reports_retries(monkeypatch, 0)
    calls, handler = _scripted(408)

    result = await adapter(handler, max_retries=2).extract(make_request())

    assert len(calls) == 2
    [trace] = traces
    assert trace.sent == 2
    assert result.retries_taken == 1


async def test_the_sdks_value_is_kept_when_above_the_send_count(
    monkeypatch: pytest.MonkeyPatch, traces: list[Any]
) -> None:
    # The floor never lowers the SDK's own count.
    _sdk_reports_retries(monkeypatch, 3)
    _calls, handler = _scripted()

    result = await adapter(handler, max_retries=2).extract(make_request())

    [trace] = traces
    assert trace.sent == 1
    assert result.retries_taken == 3


async def test_retries_taken_is_logged_on_the_call_line(traces: list[Any]) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    _calls, handler = _scripted(408)

    await adapter(handler, max_retries=2).extract(make_request())

    [line] = [entry for entry in _lines(stream) if entry["event"] == "llm.call"]
    assert line["retries_taken"] == 1


async def test_parsing_the_reply_is_inside_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    # A reply whose parsing runs past the deadline is a timeout (the 200 was billed),
    # never a result delivered late.
    monkeypatch.setattr(adapter_module, "DEADLINE_SLACK_SECONDS", 0.0)
    real_parse = anthropic.AsyncAPIResponse.parse

    async def slow_parse(self: Any, **kwargs: Any) -> Any:
        await asyncio.sleep(5)
        return await real_parse(self, **kwargs)

    monkeypatch.setattr(anthropic.AsyncAPIResponse, "parse", slow_parse)

    client = adapter(lambda _r: ok_response(), timeout_seconds=0.1, max_retries=2)
    with pytest.raises(LLMError) as raised:
        await client.extract(make_request())

    assert raised.value.code == "llm_timeout"
    assert not raised.value.transient


async def test_a_retried_call_records_the_same_cassette_as_an_unretried_one(
    tmp_path: Path, traces: list[Any]
) -> None:
    # Q-PR9-2: retries_taken describes the transport, not the answer; never recorded.
    request = make_request()
    _calls, retried_handler = _scripted(529)

    retried = await RecordingLLMClient(
        adapter(retried_handler, max_retries=2), tmp_path / "retried", before_write=_allow
    ).extract(request)
    plain = await RecordingLLMClient(
        adapter(lambda _r: ok_response(request_id="req_final"), max_retries=2),
        tmp_path / "plain",
        before_write=_allow,
    ).extract(request)

    assert (retried.retries_taken, plain.retries_taken) == (1, 0)
    [retried_file] = (tmp_path / "retried").iterdir()
    [plain_file] = (tmp_path / "plain").iterdir()
    assert retried_file.name == plain_file.name == f"{request.fingerprint()}.json"
    retried_cassette = json.loads(retried_file.read_text(encoding="utf-8"))
    plain_cassette = json.loads(plain_file.read_text(encoding="utf-8"))
    assert set(retried_cassette) == set(plain_cassette)
    assert "retries_taken" not in retried_cassette
    assert retried_cassette | {"latency_ms": 0} == plain_cassette | {"latency_ms": 0}


def _allow(_path: Path) -> None:
    """A guard that allows every write."""


# ----- logging -----


def _lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line]


async def test_log_line_has_accounting_and_no_prompt_or_output() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)

    await adapter(lambda _r: ok_response(request_id="req_log")).extract(make_request())

    output = stream.getvalue()
    for leaked in (SYSTEM, PO_TEXT, VALID_OUTPUT, API_KEY, '"po"'):
        assert leaked not in output
    [line] = [entry for entry in _lines(stream) if entry["event"] == "llm.call"]
    assert line == line | {
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "prompt_version": "extract_po/v1",
        "schema_version": "answer.v1",
        "outcome": "ok",
        "input_tokens": 1000,
        "output_tokens": 200,
        "cost_usd": "0.004000",
        "provider_request_id": "req_log",
        "validation_error_count": 0,
    }


async def test_failure_log_line_has_code_and_no_provider_text() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    error_body = {"type": "error", "error": {"type": "x", "message": PO_TEXT}}

    with pytest.raises(LLMError):
        await adapter(lambda _r: httpx2.Response(400, json=error_body)).extract(make_request())

    assert PO_TEXT not in stream.getvalue()
    [line] = [entry for entry in _lines(stream) if entry["event"] == "llm.call"]
    assert line["outcome"] == "llm_bad_request"


async def test_no_effort_means_the_key_is_not_sent() -> None:
    # The mapping model (Haiku) may not support `effort`: None leaves the model default.
    seen: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        return ok_response()

    await adapter(handler).extract(make_request(effort=None))
    [request] = seen
    assert "effort" not in body_of(request)["output_config"]
    assert "format" in body_of(request)["output_config"]


# ----- schema sent to the provider -----

_UNSUPPORTED = (
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "multipleOf",
    "minLength",
    "maxLength",
    "pattern",
    "minItems",
    "maxItems",
)


def _walk(node: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if isinstance(node, dict):
        found.append(node)
        for value in node.values():
            found.extend(_walk(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_walk(value))
    return found


@pytest.mark.parametrize("model", [PurchaseOrderExtraction, ColumnMapping])
def test_extraction_schema_is_in_the_providers_supported_subset(model: type[BaseModel]) -> None:
    schema = provider_schema(model)

    for node in _walk(schema):
        for keyword in _UNSUPPORTED:
            assert keyword not in node
        if node.get("type") == "object":
            assert node.get("additionalProperties") is False
            assert set(node.get("required", [])) == set(node.get("properties", {}))


def test_dropped_constraints_are_still_enforced_by_our_model() -> None:
    # The API no longer sees `maximum: 1` on confidence or the decimal pattern; Pydantic does.
    with pytest.raises(ValidationError):
        Answer.model_validate_json('{"kind": "po", "score": 1.5}')
