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
from app.extraction import extract
from app.llm import factory
from app.llm.errors import LLMError
from app.llm.fake import FakeLLMClient, FakeResponse
from app.llm.providers import anthropic as anthropic_provider
from evals import live, recordings, run
from tests.evals.replay_support import oracle_answer

# The extract_po version the runner loads ("extract_po/v2" since prompt v2 T5).
EXTRACT_PROMPT = f"extract_po/v{extract.PROMPT_VERSION}"
EXTRACT_STEM = EXTRACT_PROMPT.replace("/", "-")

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
        # The default, set so a developer's environment never changes the reserves.
        "LLM_MAX_RETRIES": "2",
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
    # M1 PR 9b: a live run keys document_id like replay does, so recordings replay.
    assert config.pipeline.document_salt == recordings.EVAL_DOCUMENT_SALT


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


def test_the_worst_case_is_twice_each_first_requests_reserve_with_its_retries(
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
        # Two calls per case (the schema retry), each with LLM_MAX_RETRIES=2 transport
        # retries that may each be billed (`sec` L3).
        expected += 2 * 3 * live.reserve_usd(request)

    code, out, _ = main(capsys, *LIVE, "--max-cost-usd", "5")

    assert code == 11
    assert (
        f"  worst case ${expected} (every attempt at its reserve, 2 transport retries per call),"
        " cap $5\n"
    ) in out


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
    (report_file,) = run.REPORTS_DIR.glob(f"*-live-{EXTRACT_STEM}-claude-sonnet-5-5.json")
    data = json.loads(report_file.read_text(encoding="utf-8"))
    assert data["mode"] == "live"
    assert data["budget"] == {"spent_usd": "0.000000", "cap_usd": "5"}
    assert data["totals"]["header_correct"] == data["totals"]["header_scored"] > 0


def test_a_call_over_the_cap_is_never_sent(
    fixtures: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.evals.support import parsed

    # Each call costs its full output allowance; the cap leaves room for one call (and its
    # two transport retries) only.
    fake = FakeLLMClient(answers(PDF, EMAIL, output_tokens=16000))
    use_client(monkeypatch, fake)
    config = live.live_config()
    request = live.first_request(parsed(EMAIL), config.pipeline)
    assert request is not None
    cap = 3 * live.reserve_usd(request) + live.reserve_usd(request) / 2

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


@pytest.mark.parametrize(
    "argv",
    [
        ["--liv", "--max-cost-usd", "5", "--yes"],
        ["--l", "--max-cost-usd", "5", "--yes"],
        ["--live", "--max-cost", "5", "--yes"],
        ["--live", "--max-cost-usd", "5", "--ye"],
    ],
)
def test_an_abbreviated_flag_is_a_usage_error_and_sends_nothing(
    argv: list[str],
    fixtures: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `sec` M1: argparse expands unique prefixes by default, so `--liv` meant `--live` and
    # `--ye` meant `--yes`: a go-ahead or a paid run must be asked for by its full name.
    fake = FakeLLMClient(answers(PDF, EMAIL, SHEET, IMAGE))
    use_client(monkeypatch, fake)

    code = run.main(argv)
    out, err = capsys.readouterr()

    assert code == run.EXIT_USAGE == 2
    assert out == ""
    assert "unrecognized arguments" in err or "required" in err
    assert fake.requests == []
    assert not run.REPORTS_DIR.exists()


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
        prompt_version=EXTRACT_PROMPT,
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

    from app.llm.types import TextPart
    from tests.llm.helpers import fake_image

    image = fake_image(b"\x89PNG")
    request = _request(MAPPING_MODEL, TextPart("t" * 100), image, image, max_output_tokens=4000)

    # 100 tokens of text + 2 x 2,000 per image, at Haiku's long-prompt rates ($0.50 / $2.50).
    assert live.estimated_input_tokens(request) == 4100
    assert live.reserve_usd(request) == Decimal("0.012050")


def test_a_model_without_a_price_is_never_sent() -> None:
    from app.llm.types import TextPart

    with pytest.raises(live.BudgetExceededError):
        live.reserve_usd(_request("claude-unpriced-9", TextPart("t")))


def test_the_configuration_carries_the_transport_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_live_env(monkeypatch, LLM_MAX_RETRIES="0")
    monkeypatch.setattr(factory, "create_llm_client", lambda _s: FakeLLMClient())

    assert live.live_config().max_retries == 0


@pytest.mark.parametrize(("max_retries", "attempts"), [(0, 1), (2, 3)])
def test_a_calls_reserve_covers_every_transport_retry(max_retries: int, attempts: int) -> None:
    # `sec` L3: the SDK re-sends on 408/409/connection errors inside one `extract()`; each
    # attempt may be billed, but only the final one's cost comes back.
    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))

    reserve = live.call_reserve_usd(request, max_retries=max_retries)

    assert reserve == attempts * live.reserve_usd(request)


@pytest.mark.parametrize(("max_retries", "sent"), [(0, 1), (2, 0)])
async def test_the_budget_reserves_every_attempt_before_sending(
    max_retries: int, sent: int
) -> None:
    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))
    cap = 2 * live.reserve_usd(request)  # one attempt fits, three don't
    inner = FakeLLMClient([FakeResponse(raw_output='{"kind": "po", "score": 1}')])
    budget = live.BudgetedClient(inner, cap, max_retries=max_retries)

    if sent:
        await budget.extract(request)
    else:
        with pytest.raises(live.BudgetExceededError):
            await budget.extract(request)

    assert (budget.sent, len(inner.requests)) == (sent, sent)


@pytest.mark.parametrize(("max_retries", "code", "sent"), [("2", 14, 0), ("0", 0, 1)])
def test_a_call_that_fits_once_but_not_with_its_retries_is_never_sent(
    max_retries: str,
    code: int,
    sent: int,
    fixtures: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from tests.evals.support import parsed

    fake = FakeLLMClient(answers(EMAIL))
    use_client(monkeypatch, fake)
    monkeypatch.setenv("LLM_MAX_RETRIES", max_retries)
    request = live.first_request(parsed(EMAIL), live.live_config().pipeline)
    assert request is not None
    cap = 2 * live.reserve_usd(request)  # fits 1x, not 3x

    result, _, err = main(capsys, *LIVE, "--max-cost-usd", str(cap), "--yes", "--case", EMAIL)

    assert result == code
    assert len(fake.requests) == sent
    if code:
        assert err.startswith("evals: live budget reached, the next call was not sent (0 of 1")


async def test_a_failed_call_counts_its_reserve() -> None:
    from decimal import Decimal

    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))
    budget = live.BudgetedClient(
        FakeLLMClient([LLMError("llm_timeout")]), Decimal(1), max_retries=2
    )

    with pytest.raises(LLMError):
        await budget.extract(request)

    # Every attempt the SDK may have made counts (`sec` L3).
    assert (budget.sent, budget.spent) == (1, 3 * live.reserve_usd(request))


# --- billed transport retries (M1-LIVE-RETRIES) --------------------------------------------


@pytest.mark.parametrize("retries_taken", [0, 1, 2])
async def test_each_transport_retry_adds_one_attempts_reserve(retries_taken: int) -> None:
    from decimal import Decimal

    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))
    answer = FakeResponse(
        raw_output='{"kind": "po", "score": 1}',
        input_tokens=1000,
        output_tokens=200,
        retries_taken=retries_taken,
    )
    budget = live.BudgetedClient(FakeLLMClient([answer]), Decimal(1), max_retries=2)

    result = await budget.extract(request)

    assert result.cost_usd == Decimal("0.004000")
    # One attempt's reserve per retry, not the whole call's (which covers every attempt).
    assert budget.spent == Decimal("0.004000") + retries_taken * live.reserve_usd(request)


async def test_a_call_without_a_cost_still_adds_its_whole_reserve() -> None:
    from decimal import Decimal

    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))
    answer = FakeResponse(raw_output='{"kind": "po", "score": 1}', retries_taken=1)

    class _NoCost:
        """A result whose cost is unknown (a reply priced by neither model id)."""

        provider = "fake"

        async def extract(self, req: Any) -> Any:
            from dataclasses import replace

            return replace(await FakeLLMClient([answer]).extract(req), cost_usd=None)

    budget = live.BudgetedClient(_NoCost(), Decimal(1), max_retries=2)

    result = await budget.extract(request)

    assert result.cost_usd is None
    assert budget.spent == live.call_reserve_usd(request, max_retries=2)


@pytest.mark.parametrize(("retries_taken", "code", "sent"), [(0, 0, 2), (1, 14, 1)])
def test_a_billed_retry_can_stop_the_next_call(
    retries_taken: int,
    code: int,
    sent: int,
    fixtures: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from dataclasses import replace

    from tests.evals.support import parsed

    first, second = answers(EMAIL, PDF)  # run order: the eml, then the pdf
    fake = FakeLLMClient([replace(first, retries_taken=retries_taken), second])
    use_client(monkeypatch, fake)
    pipeline = live.live_config().pipeline
    eml = live.first_request(parsed(EMAIL), pipeline)
    pdf = live.first_request(parsed(PDF), pipeline)
    assert eml is not None and pdf is not None
    # The eml's answer costs nothing (no tokens): the pdf's call (3 attempts) fits after
    # it, unless the eml's billed retry (one attempt's reserve) is charged too.
    cap = 3 * live.reserve_usd(pdf) + live.reserve_usd(eml) / 2
    assert 3 * live.reserve_usd(eml) <= cap  # the first call fits either way

    result, _, err = main(
        capsys, *LIVE, "--max-cost-usd", str(cap), "--yes", "--case", EMAIL, "--case", PDF
    )

    assert result == code
    assert len(fake.requests) == sent
    if code:
        assert err == (
            "evals: live budget reached, the next call was not sent"
            f" (1 of 2 case(s) done, ${live.reserve_usd(eml)} of ${cap} spent)\n"
        )


# --- --record end to end, over the real adapter and a mock transport (T7) ------------------

# One case per kind of call: a PDF and an EML (extract_po), a CSV (map_columns).
RECORDED = (PDF, EMAIL, SHEET)
PRIVATE_NAME = "acme_customer_po"


@pytest.fixture
def three(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A tmp copy of the three committed cases standing in for FIXTURES_DIR."""
    from app.extraction.inputs import parse_document

    root = tmp_path / "fixtures"
    for name in RECORDED:
        shutil.copytree(run.FIXTURES_DIR / name, root / name)
    monkeypatch.setattr(run, "FIXTURES_DIR", root)
    monkeypatch.setattr(run, "parse_source", parse_document)
    return root


class Provider:
    """The mock transport's answers: the truth of the case the request is about, found
    by the PO number in the request's document text (the CSV's is its mapping call)."""

    def __init__(self) -> None:
        self.requests: list[httpx2.Request] = []
        self.by_po = {
            json.loads((run.FIXTURES_DIR / name / "expected.json").read_text(encoding="utf-8"))[
                "header"
            ]["customer_po_number"]: name
            for name in (PDF, EMAIL)
        }

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        from tests.llm.helpers import message_body

        self.requests.append(request)
        body = json.loads(request.content)
        text = " ".join(
            block.get("text", "")
            for block in body["messages"][0]["content"]
            if isinstance(block, dict)
        )
        if "<table_" in text:
            name = SHEET
        else:
            (name,) = [n for po, n in self.by_po.items() if po in text]
        return httpx2.Response(
            200,
            json=message_body(oracle_answer(name), model=body["model"]),
            headers={"request-id": f"req_{name}"},
        )


def _tree(root: Path) -> list[str]:
    if not root.exists():
        return []
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*"))


def _every_output(out: str, err: str) -> str:
    """stdout, stderr, the reports, the cassettes and run.json, as one text."""
    texts = [out, err]
    for folder in (run.REPORTS_DIR, run.RECORDINGS_DIR):
        texts += [p.read_text(encoding="utf-8") for p in sorted(folder.rglob("*")) if p.is_file()]
    return "\n".join(texts)


def test_record_writes_cassettes_and_run_json_that_replay_to_the_live_score(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    set_live_env(monkeypatch)
    provider = Provider()
    built = mock_adapter(provider)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert (code, err) == (0, ""), err
    assert len(built) == 1
    assert len(provider.requests) == 3
    # The marker is really the key the adapter sent, and it is nowhere else.
    assert {r.headers["authorization"] for r in provider.requests} == {f"Bearer {KEY_MARKER}"}
    assert KEY_MARKER not in _every_output(out, err)
    # Nor the evals' document_id salt (public, but a salt is never written anywhere).
    salt = recordings.EVAL_DOCUMENT_SALT
    for form in (salt.decode("ascii"), salt.hex(), salt.hex().upper()):
        assert form not in _every_output(out, err)
    tree = _tree(run.RECORDINGS_DIR)
    assert [t for t in tree if "/" not in t] == sorted([*RECORDED, "run.json"])
    assert all(len(list((run.RECORDINGS_DIR / n).glob("*.json"))) == 1 for n in RECORDED)
    settings = recordings.read_run(run.RECORDINGS_DIR)
    assert settings is not None
    assert settings.prompts == recordings.RECORDING_PROMPTS
    assert (settings.extraction.model, settings.mapping.model) == (EXTRACTION_MODEL, MAPPING_MODEL)
    assert (settings.extraction.max_output_tokens, settings.extraction.effort) == (16000, "medium")
    assert (settings.mapping.max_output_tokens, settings.mapping.effort) == (4000, None)
    cassette = json.loads(next((run.RECORDINGS_DIR / EMAIL).glob("*.json")).read_text("utf-8"))
    assert (cassette["provider"], cassette["provider_request_id"]) == ("anthropic", f"req_{EMAIL}")

    # The same cassettes replay as CI would (no key, no adapter) to a full score.
    monkeypatch.delenv("LLM_API_KEY")
    monkeypatch.setattr(factory, "create_llm_client", _never)
    code, out, err = main(capsys, "--replay")
    assert (code, err) == (0, "")
    assert "evals: 3 case(s) scored (0 private), 0 failed extraction(s)\n" in out
    assert len(provider.requests) == 3


def test_a_request_that_changes_between_record_and_replay_exits_16(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    import dataclasses

    from app.extraction.inputs import parse_document

    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    # The EML parses to other text the second time: its replayed request has another
    # fingerprint than the recorded one (a nondeterministic request, risk R5).
    seen: set[bytes] = set()

    def drifting(data: bytes) -> Any:
        document = parse_document(data)
        if data in seen and document.kind == "eml" and document.text is not None:
            return dataclasses.replace(document, text=document.text + "\n")
        seen.add(data)
        return document

    monkeypatch.setattr(run, "parse_source", drifting)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == run.EXIT_RECORD_REPLAY == 16
    assert err == "evals: 1 recorded case(s) do not replay to the live score\n"
    assert "3 case(s) scored" in out  # scored and reported before the check
    assert len(provider.requests) == 3


def test_an_unpinned_prompt_refuses_to_record_before_any_request(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    # What a local, uncommitted prompt edit looks like to the runner.
    monkeypatch.setitem(recordings.RECORDING_PROMPTS, EXTRACT_PROMPT, "f" * 64)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == run.EXIT_RECORD_PROMPT == 12
    loaded = recordings.current_prompts()[EXTRACT_PROMPT]
    assert err == (
        "evals: --record needs the pinned prompts:"
        f" {EXTRACT_PROMPT} loaded {loaded[:12]} pinned {'f' * 12}\n"
    )
    assert out == ""
    assert provider.requests == []
    assert not run.RECORDINGS_DIR.exists()


def test_an_existing_case_folder_refuses_to_record_before_any_request(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    (run.RECORDINGS_DIR / EMAIL).mkdir(parents=True)

    code, _, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == run.EXIT_RECORD_REFUSED == 13
    assert err == (
        "evals: 1 case(s) refused for recording (not a synthetic committed fixture,"
        f" or the recording folder exists): {EMAIL}\n"
    )
    assert provider.requests == []
    assert _tree(run.RECORDINGS_DIR) == [EMAIL]  # nothing written, not even run.json


def test_a_run_json_with_other_settings_refuses_to_record(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    from tests.evals.replay_support import RUN_SETTINGS, write_run_file

    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    write_run_file(run.RECORDINGS_DIR, RUN_SETTINGS)  # other models

    code, _, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == 13
    assert err == "evals: recording refused: recordings/run.json exists with other settings\n"
    assert provider.requests == []


def test_a_write_the_guard_refuses_stops_the_run_and_leaves_no_cassette(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    # The preflight passed, but the guard refuses at write time (it runs again there).
    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    real = recordings.check_recordable
    probe = "0" * 64 + ".json"

    def refuse_real_writes(case: Any, meta: Any, cassette: Path) -> None:
        real(case, meta, cassette)
        if cassette.name != probe:
            raise recordings.RecordRefusedError(
                "a public case needs a meta.json with synthetic: true"
            )

    monkeypatch.setattr(recordings, "check_recordable", refuse_real_writes)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == 13
    assert err.startswith("evals: recording refused: a public case needs a meta.json")
    assert len(provider.requests) == 1  # the first case's answer came back, then the stop
    assert _tree(run.RECORDINGS_DIR) == ["run.json"]  # no case folder, no cassette
    assert "scored" not in out


def test_a_private_case_records_only_under_recordings_private(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    set_live_env(monkeypatch)
    shutil.copytree(three / EMAIL, three / "private" / PRIVATE_NAME)
    provider = Provider()
    mock_adapter(provider)

    code, out, err = main(
        capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record", "--include-private"
    )

    assert (code, err) == (0, ""), err
    assert len(provider.requests) == 4
    tree = _tree(run.RECORDINGS_DIR)
    assert [t for t in tree if "/" not in t] == sorted([*RECORDED, "private", "run.json"])
    assert [t for t in tree if t.startswith("private/") and t.count("/") == 1] == [
        f"private/{PRIVATE_NAME}"
    ]
    assert len(list((run.RECORDINGS_DIR / "private" / PRIVATE_NAME).glob("*.json"))) == 1
    everything = _every_output(out, err)
    assert PRIVATE_NAME not in out + err
    assert KEY_MARKER not in everything
    (report_file,) = run.REPORTS_DIR.glob("*.json")
    assert PRIVATE_NAME not in report_file.read_text(encoding="utf-8")


def test_the_live_runner_never_names_the_recording_client() -> None:
    package = Path(run.__file__).resolve().parent
    for name in ("run.py", "live.py"):
        assert "RecordingLLMClient" not in (package / name).read_text(encoding="utf-8")


# --- T10 (qa): tests for the mutants that survived the hand-mutation pass -------------------


async def test_a_call_whose_reserve_meets_the_cap_exactly_is_sent() -> None:
    # The rule is "never over the cap" (spent + reserve > cap refuses): a reserve equal to
    # the room left is still sent, a millionth more is not.
    from decimal import Decimal

    from app.llm.types import TextPart

    request = _request(EXTRACTION_MODEL, TextPart("t" * 999))
    reserve = live.call_reserve_usd(request, max_retries=2)
    answer = FakeResponse(raw_output='{"kind": "po", "score": 1}')

    exact = live.BudgetedClient(FakeLLMClient([answer]), reserve, max_retries=2)
    await exact.extract(request)
    assert exact.sent == 1

    short = FakeLLMClient([answer])
    with pytest.raises(live.BudgetExceededError):
        await live.BudgetedClient(short, reserve - Decimal("0.000001"), max_retries=2).extract(
            request
        )
    assert short.requests == []


def test_record_without_yes_writes_nothing_and_sends_nothing(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    # The preflight passes, the plan is printed, and then nothing: not even run.json.
    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--record")

    assert code == run.EXIT_LIVE_NOT_CONFIRMED == 11
    assert err == "evals: live run not confirmed: nothing was sent (--yes)\n"
    assert out.endswith("  record: yes\n")
    assert provider.requests == []
    assert not run.RECORDINGS_DIR.exists()
    assert not run.REPORTS_DIR.exists()


def test_a_cassette_that_replays_to_another_score_exits_16(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    # Every request replays (no miss), but one cassette now holds another answer than the
    # live call returned: the post-record check compares scores, not only misses.
    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    real_replay = run._replay

    def replay_after_an_edit(*args: Any, **kwargs: Any) -> Any:
        (path,) = (run.RECORDINGS_DIR / EMAIL).glob("*.json")
        cassette = json.loads(path.read_text(encoding="utf-8"))
        answer = json.loads(cassette["raw_output"])
        answer["header"]["customer_po_number"] = "OTHER-1"
        cassette["raw_output"] = json.dumps(answer)
        path.write_text(json.dumps(cassette), encoding="utf-8")
        return real_replay(*args, **kwargs)

    monkeypatch.setattr(run, "_replay", replay_after_an_edit)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == run.EXIT_RECORD_REPLAY == 16
    assert err == "evals: 1 recorded case(s) do not replay to the live score\n"
    assert "3 case(s) scored" in out
    assert len(provider.requests) == 3


def test_the_pin_check_comes_before_the_preflight(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    # Every refusal applies: an unpinned prompt (12) wins over an existing case folder and
    # a run.json with other settings (13, the second one raised by the preflight itself).
    from tests.evals.replay_support import RUN_SETTINGS, write_run_file

    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    monkeypatch.setitem(recordings.RECORDING_PROMPTS, "map_columns/v1", "e" * 64)
    (run.RECORDINGS_DIR / EMAIL).mkdir(parents=True)
    write_run_file(run.RECORDINGS_DIR, RUN_SETTINGS)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == run.EXIT_RECORD_PROMPT == 12
    assert err.startswith("evals: --record needs the pinned prompts: map_columns/v1 loaded ")
    assert out == ""
    assert provider.requests == []
    assert _tree(run.RECORDINGS_DIR) == sorted([EMAIL, "run.json"])


def test_a_source_that_does_not_parse_stops_a_live_run_before_the_plan(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    # Every source is parsed before the plan (as built, ahead of D6): a broken one is 21
    # with no plan printed and no request, even with --yes.
    from app.extraction.inputs import InputError, parse_document

    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    broken = (three / EMAIL / "source.eml").read_bytes()

    def parse(data: bytes) -> Any:
        if data == broken:
            raise InputError("empty_document")
        return parse_document(data)

    monkeypatch.setattr(run, "parse_source", parse)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == run.EXIT_INVALID_FIXTURE == 21
    assert err == f"evals: 1 case(s) whose source does not parse: {EMAIL}\n"
    assert out == ""
    assert provider.requests == []
    assert not run.RECORDINGS_DIR.exists()


def test_a_cassette_that_appears_before_the_exclusive_create_exits_13(
    three: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    mock_adapter: Callable[[Handler], list[Any]],
) -> None:
    # A file planted at the cassette path after the guard's second check: the exclusive
    # create refuses it, the planted file is left as it is, and the run stops with 13.
    set_live_env(monkeypatch)
    provider = Provider()
    mock_adapter(provider)
    real = recordings.check_recordable
    planted: list[Path] = []

    def plant_after_mkdir(case: Any, meta: Any, cassette: Path) -> None:
        real(case, meta, cassette)
        if cassette.parent.is_dir() and not planted:
            cassette.write_text("PLANTED", encoding="utf-8")
            planted.append(cassette)

    monkeypatch.setattr(recordings, "check_recordable", plant_after_mkdir)

    code, out, err = main(capsys, *LIVE, "--max-cost-usd", "5", "--yes", "--record")

    assert code == run.EXIT_RECORD_REFUSED == 13
    # The spend is the mock answer's real cost: only the fixed parts are pinned.
    assert err.startswith(
        "evals: recording refused: a cassette exists already (0 of 3 case(s) done, $"
    )
    assert err.endswith(" of $5 spent)\n")
    assert "scored" not in out
    assert len(provider.requests) == 1
    (path,) = planted
    assert path.read_text(encoding="utf-8") == "PLANTED"
