"""Live mode of the eval runner (M1 PR 8 T4-T7): configuration, budget, recording.

No test here opens a network connection or reaches the provider. The real
`AnthropicLLMClient` is only ever built over an `httpx2.MockTransport` (`mock_adapter`);
`conftest.py` still blocks the real httpx2 transports. The runner tests' socket guard
(`socket.socket` replaced) would break `asyncio.run` on Windows, whose event loop opens a
localhost socket pair for its self-pipe, so this module blocks name resolution and
outgoing connections instead (plan "Live-test guard").
"""

import socket
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.llm import factory
from app.llm.errors import LLMError
from app.llm.fake import FakeLLMClient
from app.llm.providers import anthropic as anthropic_provider
from evals import live, run

# Planted as LLM_API_KEY: it must never appear in any output, file or report.
KEY_MARKER = "sk-ant-MARKER-KEY-5f1e9c0d7b"
EXTRACTION_MODEL = "claude-sonnet-5-5"
MAPPING_MODEL = "claude-haiku-5-5"


@pytest.fixture(autouse=True)
def _guards(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _no_network(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a live eval test must never open a network connection")

    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    monkeypatch.setattr(socket, "create_connection", _no_network)
    # Never the developer's .env files: only what a test puts in the environment.
    monkeypatch.setattr(live, "load_settings", lambda: Settings(_env_file=None))
    monkeypatch.setattr(run, "RECORDINGS_DIR", tmp_path / "recordings")
    monkeypatch.setattr(run, "BASELINE_PATH", tmp_path / "baseline.json")
    monkeypatch.setattr(run, "REPORTS_DIR", tmp_path / "reports")


def set_live_env(monkeypatch: pytest.MonkeyPatch, **overrides: str | None) -> None:
    values: dict[str, str | None] = {
        "LLM_PROVIDER": "anthropic",
        "LLM_API_KEY": KEY_MARKER,
        "LLM_EXTRACTION_MODEL": EXTRACTION_MODEL,
        "LLM_MAPPING_MODEL": MAPPING_MODEL,
        **overrides,
    }
    for name, value in values.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


Handler = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture
def mock_adapter(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Handler], list[Any]]]:
    """The real factory and the real adapter, over an `httpx2.MockTransport`: returns the
    list the adapters it builds are appended to."""
    built: list[Any] = []

    def install(handler: Handler) -> list[Any]:
        real = anthropic_provider.AnthropicLLMClient

        class _Mocked(real):  # type: ignore[misc, valid-type]
            def __init__(self, **kwargs: Any) -> None:
                super().__init__(
                    **kwargs,
                    http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)),
                )
                built.append(self)

        monkeypatch.setattr(anthropic_provider, "AnthropicLLMClient", _Mocked)
        return built

    yield install


def _never(_request: httpx2.Request) -> httpx2.Response:
    raise AssertionError("no request expected")


# --- configuration (T4) --------------------------------------------------------------------


def test_a_complete_configuration_builds_the_adapter_through_the_factory(
    monkeypatch: pytest.MonkeyPatch, mock_adapter: Callable[[Handler], list[Any]]
) -> None:
    set_live_env(monkeypatch, LLM_EFFORT="high", LLM_MAX_OUTPUT_TOKENS="8000")
    built = mock_adapter(_never)

    config = live.live_config()

    assert built and config.client is built[0]
    assert isinstance(config.client, anthropic_provider.AnthropicLLMClient)
    extraction, mapping = config.pipeline.extraction, config.pipeline.mapping
    assert (extraction.model, extraction.max_output_tokens, extraction.effort) == (
        EXTRACTION_MODEL,
        8000,
        "high",
    )
    assert (mapping.model, mapping.max_output_tokens, mapping.effort) == (MAPPING_MODEL, 4000, None)


@pytest.mark.parametrize(
    ("overrides", "names"),
    [
        ({"LLM_API_KEY": None}, "LLM_API_KEY"),
        ({"LLM_API_KEY": "   "}, "LLM_API_KEY"),
        ({"LLM_EXTRACTION_MODEL": None}, "LLM_EXTRACTION_MODEL"),
        ({"LLM_MAPPING_MODEL": None}, "LLM_MAPPING_MODEL"),
        (
            {"LLM_API_KEY": None, "LLM_EXTRACTION_MODEL": None, "LLM_MAPPING_MODEL": None},
            "LLM_API_KEY, LLM_EXTRACTION_MODEL, LLM_MAPPING_MODEL",
        ),
        (
            {"LLM_EXTRACTION_MODEL": "claude-unpriced-9"},
            "LLM_EXTRACTION_MODEL (no price: the cost can't be bounded)",
        ),
        (
            {"LLM_MAPPING_MODEL": "claude-unpriced-9"},
            "LLM_MAPPING_MODEL (no price: the cost can't be bounded)",
        ),
        ({"LLM_PROVIDER": "fake"}, "LLM_PROVIDER (must be anthropic)"),
        ({"LLM_TIMEOUT_SECONDS": "10"}, "the settings do not validate"),
        ({"LLM_EFFORT": f"bogus-{KEY_MARKER}"}, "the settings do not validate"),
    ],
)
def test_an_incomplete_configuration_names_settings_only_and_builds_nothing(
    overrides: dict[str, str | None],
    names: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_live_env(monkeypatch, **overrides)

    def _no_client(_settings: Settings) -> None:
        raise AssertionError("no client may be built on a refused configuration")

    monkeypatch.setattr(factory, "create_llm_client", _no_client)

    with pytest.raises(live.LiveConfigError) as caught:
        live.live_config()

    assert str(caught.value) == names
    assert caught.value.__cause__ is None
    assert KEY_MARKER not in str(caught.value)
    assert "claude-unpriced-9" not in str(caught.value)


def test_a_variable_the_adapter_refuses_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, mock_adapter: Callable[[Handler], list[Any]]
) -> None:
    set_live_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://elsewhere.invalid")
    built = mock_adapter(_never)

    with pytest.raises(live.LiveConfigError) as caught:
        live.live_config()

    assert str(caught.value) == "refused env var(s) set: ANTHROPIC_BASE_URL"
    assert built == []


def test_the_default_settings_loader_reads_settings_as_everywhere_else() -> None:
    import inspect

    from evals import live as module

    source = inspect.getsource(module)
    assert "return Settings()" in source
    assert "os.environ" not in source


def test_the_key_is_a_secret_and_never_formatted(monkeypatch: pytest.MonkeyPatch) -> None:
    set_live_env(monkeypatch)
    monkeypatch.setattr(factory, "create_llm_client", lambda _s: FakeLLMClient())

    config = live.live_config()

    assert KEY_MARKER not in repr(config)
    settings = live.load_settings()
    assert isinstance(settings.llm_api_key, SecretStr)
    assert KEY_MARKER not in repr(settings) + str(settings)


def test_a_factory_error_is_reported_by_its_fixed_text(monkeypatch: pytest.MonkeyPatch) -> None:
    set_live_env(monkeypatch)

    def _refuse(_settings: Settings) -> None:
        raise LLMError("llm_config")

    monkeypatch.setattr(factory, "create_llm_client", _refuse)

    with pytest.raises(live.LiveConfigError, match=r"^llm_config$"):
        live.live_config()


# The arguments every live run needs (T5 adds the cost cap).
LIVE = ["--live"]


@pytest.mark.parametrize("missing", ["LLM_API_KEY", "LLM_MAPPING_MODEL"])
def test_the_runner_exits_10_with_names_only_and_never_the_key(
    missing: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    set_live_env(monkeypatch, **{missing: None})
    if missing != "LLM_API_KEY":
        monkeypatch.setenv("LLM_API_KEY", KEY_MARKER)

    def _no_client(_settings: Settings) -> None:
        raise AssertionError("no client may be built on a refused configuration")

    monkeypatch.setattr(factory, "create_llm_client", _no_client)

    code = run.main([*LIVE, "--fixtures", "absent-folder"])
    out, err = capsys.readouterr()

    assert code == run.EXIT_LIVE_CONFIG == 10
    assert err == f"evals: live configuration incomplete: {missing}\n"
    assert out == ""
    assert KEY_MARKER not in out + err
