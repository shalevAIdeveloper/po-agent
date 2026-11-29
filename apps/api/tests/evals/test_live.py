"""Live mode of the eval runner (M1 PR 8 T4-T7): configuration, budget, recording.

No test here opens a network connection or reaches the provider. The real
`AnthropicLLMClient` is only ever built over an `httpx2.MockTransport` (`mock_adapter`);
`conftest.py` still blocks the real httpx2 transports. The runner tests' socket guard
(`socket.socket` replaced) would break `asyncio.run` on Windows, whose event loop opens a
localhost socket pair for its self-pipe, so this module blocks name resolution and
outgoing connections instead (plan "Live-test guard").
"""

import json
import shutil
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
from app.llm.fake import FakeLLMClient, FakeResponse
from app.llm.providers import anthropic as anthropic_provider
from evals import live, run
from tests.evals.replay_support import oracle_answer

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

    code = run.main([*LIVE, "--max-cost-usd", "5", "--fixtures", "absent-folder"])
    out, err = capsys.readouterr()

    assert code == run.EXIT_LIVE_CONFIG == 10
    assert err == f"evals: live configuration incomplete: {missing}\n"
    assert out == ""
    assert KEY_MARKER not in out + err


# --- a live run over copies of committed cases (T5-T7) -------------------------------------

EMAIL = "eml_plain_inline_table"
SHEET = "csv_semicolon_delimiter"
IMAGE = "scan_png_screenshot"
PDF = "pdf_grid_basic"


@pytest.fixture
def fixtures(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A tmp copy of four committed cases standing in for FIXTURES_DIR (so they are
    public), parsed in this process (test_replay_e2e runs the parse child)."""
    from app.extraction.inputs import parse_document

    root = tmp_path / "fixtures"
    for name in (PDF, EMAIL, SHEET, IMAGE):
        shutil.copytree(run.FIXTURES_DIR / name, root / name)
    monkeypatch.setattr(run, "FIXTURES_DIR", root)
    monkeypatch.setattr(run, "parse_source", parse_document)
    return root


def answers(*names: str, output_tokens: int = 0) -> list[FakeResponse]:
    """The truth of each case, in run order (sorted names): one call per case."""
    return [
        FakeResponse(raw_output=oracle_answer(name), output_tokens=output_tokens)
        for name in sorted(names)
    ]


def use_client(monkeypatch: pytest.MonkeyPatch, client: Any) -> None:
    set_live_env(monkeypatch)
    monkeypatch.setattr(factory, "create_llm_client", lambda _settings: client)


def main(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = run.main(list(argv))
    out, err = capsys.readouterr()
    for text in (out, err):
        assert KEY_MARKER not in text
    if code:
        assert err.count("\n") == 1 and err.startswith("evals: "), err
    return code, out, err


def test_without_yes_the_plan_is_printed_and_nothing_is_sent(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeLLMClient()
    use_client(monkeypatch, fake)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5")

    assert code == run.EXIT_LIVE_NOT_CONFIRMED == 11
    assert err == "evals: live run not confirmed: nothing was sent (--yes)\n"
    assert fake.requests == []
    assert out.startswith("evals: live plan: 4 case(s) (csv 1, eml 1, pdf 1, png 1), 0 private\n")
    assert "  at most 8 call(s), 2 per case (the schema retry), one at a time\n" in out
    assert ", cap $5\n" in out
    assert out.endswith("  record: no\n")
    assert not run.RECORDINGS_DIR.exists()
    assert not run.REPORTS_DIR.exists()


def test_the_worst_case_is_twice_each_first_requests_reserve(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from decimal import Decimal

    from tests.evals.support import parsed

    use_client(monkeypatch, FakeLLMClient())
    config = live.live_config()
    expected = Decimal(0)
    for name in (PDF, EMAIL, SHEET, IMAGE):
        request = live.first_request(parsed(name), config.pipeline)
        assert request is not None
        expected += 2 * live.reserve_usd(request)

    code, out, _ = main(capsys, *LIVE, "--max-cost-usd", "5")

    assert code == 11
    assert f"  worst case ${expected} (every call at its reserve), cap $5\n" in out


def test_a_live_run_scores_and_reports_and_writes_no_recording(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeLLMClient(answers(PDF, EMAIL, SHEET, IMAGE))
    use_client(monkeypatch, fake)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes")

    assert (code, err) == (0, "")
    assert len(fake.requests) == 4
    assert "evals: 4 case(s) scored (0 private), 0 failed extraction(s)\n" in out
    assert "live budget: $0.000000 spent of the $5 cap\n" in out
    assert not run.RECORDINGS_DIR.exists()
    (report_file,) = run.REPORTS_DIR.glob("*-live-extract_po-v1-claude-sonnet-5-5.json")
    data = json.loads(report_file.read_text(encoding="utf-8"))
    assert data["mode"] == "live"
    assert data["budget"] == {"spent_usd": "0.000000", "cap_usd": "5"}
    assert data["totals"]["header_correct"] == data["totals"]["header_scored"] > 0


def test_a_call_over_the_cap_is_never_sent(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.evals.support import parsed

    # Each call costs its full output allowance; the cap leaves room for one call only.
    fake = FakeLLMClient(answers(PDF, EMAIL, output_tokens=16000))
    use_client(monkeypatch, fake)
    config = live.live_config()
    request = live.first_request(parsed(EMAIL), config.pipeline)
    assert request is not None
    cap = live.reserve_usd(request) + live.reserve_usd(request) / 2

    code, out, err = main(
        capsys, *LIVE, "--max-cost-usd", str(cap), "--yes", "--case", EMAIL, "--case", PDF
    )

    assert code == run.EXIT_LIVE_BUDGET == 14
    assert len(fake.requests) == 1  # the eml (sorted first); the pdf call never reached it
    assert err == (
        "evals: live budget reached, the next call was not sent"
        f" (1 of 2 case(s) done, $0.160000 of ${cap} spent)\n"
    )
    assert "scored" not in out


def test_a_cap_below_the_first_reserve_sends_nothing(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeLLMClient(answers(PDF, EMAIL, SHEET, IMAGE))
    use_client(monkeypatch, fake)

    code, _, err = main(capsys, *LIVE, "--max-cost-usd", "0.01", "--yes")

    assert code == 14
    assert fake.requests == []
    assert "(0 of 4 case(s) done, $0 of $0.01 spent)" in err


@pytest.mark.parametrize(
    "argv",
    [
        ["--live"],
        ["--live", "--max-cost-usd", "0"],
        ["--live", "--max-cost-usd", "-1"],
        ["--live", "--max-cost-usd", "20.01"],
        ["--live", "--max-cost-usd", "21"],
        ["--live", "--max-cost-usd", "200"],
        ["--live", "--max-cost-usd", "abc"],
        ["--live", "--max-cost-usd", "nan"],
        ["--live", "--max-cost-usd", "Infinity"],
        ["--live", "--max-cost-usd", ""],
        ["--replay", "--max-cost-usd", "5"],
        ["--replay", "--yes"],
        ["--replay", "--record"],
        ["--replay", "--case", EMAIL],
        ["--live", "--max-cost-usd", "5", "--fail-on-regression"],
        ["--live", "--max-cost-usd", "5", "--write-baseline"],
    ],
)
def test_live_usage_errors_come_first_and_send_nothing(
    argv: list[str],
    fixtures: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = FakeLLMClient()
    use_client(monkeypatch, fake)
    monkeypatch.delenv("LLM_API_KEY")  # even before the configuration check

    code, out, _ = main(capsys, *argv, "--yes")

    assert code == run.EXIT_USAGE
    assert out == ""
    assert fake.requests == []


def test_the_highest_cap_is_twenty(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use_client(monkeypatch, FakeLLMClient())

    code, _, _ = main(capsys, *LIVE, "--max-cost-usd", "20")

    assert code == 11


def test_the_plan_counts_private_cases_and_never_names_them(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shutil.copytree(fixtures / EMAIL, fixtures / "private" / "acme_customer_po")
    use_client(monkeypatch, FakeLLMClient())

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--include-private")

    assert code == 11
    assert "acme_customer_po" not in out + err
    assert out.startswith(
        "evals: live plan: 5 case(s) (csv 1, eml 1, pdf 1, png 1), 1 private\n"
        "  1 private case(s) will be sent to the provider\n"
    )


# --- the reserve (T5) ----------------------------------------------------------------------


def _request(model: str, *parts: Any, max_output_tokens: int = 16000) -> Any:
    from app.llm.types import StructuredRequest
    from tests.llm.helpers import Answer

    return StructuredRequest(
        system="s" * 100,
        content=parts,
        output_model=Answer,
        prompt_version="extract_po/v1",
        schema_version="answer.v1",
        model=model,
        max_output_tokens=max_output_tokens,
    )


def test_the_reserve_of_a_text_request() -> None:
    from decimal import Decimal

    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))

    # (100 + 999) chars / 2 → 550 tokens at $2/M, plus 16,000 output tokens at $10/M.
    assert live.estimated_input_tokens(request) == 550
    assert live.reserve_usd(request) == Decimal("0.161100")


def test_the_reserve_of_an_image_request_at_the_highest_tier() -> None:
    from decimal import Decimal

    from app.llm.types import ImagePart, TextPart

    image = ImagePart(data=b"\x89PNG", media_type="image/png")
    request = _request(MAPPING_MODEL, TextPart("t" * 100), image, image, max_output_tokens=4000)

    # 100 tokens of text + 2 x 2,000 per image, at Haiku's long-prompt rates ($0.50 / $2.50).
    assert live.estimated_input_tokens(request) == 4100
    assert live.reserve_usd(request) == Decimal("0.012050")


def test_a_model_without_a_price_is_never_sent() -> None:
    from app.llm.types import TextPart

    with pytest.raises(live.BudgetExceededError):
        live.reserve_usd(_request("claude-unpriced-9", TextPart("t")))


async def test_a_failed_call_counts_its_reserve() -> None:
    from decimal import Decimal

    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))
    budget = live.BudgetedClient(FakeLLMClient([LLMError("llm_timeout")]), Decimal(1))

    with pytest.raises(LLMError):
        await budget.extract(request)

    assert (budget.sent, budget.spent) == (1, live.reserve_usd(request))
