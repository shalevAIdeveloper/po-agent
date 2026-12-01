"""Live mode of the eval runner (M1 PR 8): the real provider, a cost cap, an explicit go-ahead.

- **Configuration** (D2): `Settings()` (the environment, plus the repo `.env` locally, as
  everywhere else) → `app.llm.factory.create_llm_client`. The key is a `SecretStr` and is
  never formatted: every refusal names settings only (exit 10).
- **Cost** (D3): `BudgetedClient` reserves each call's worst case before sending it
  (`max_output_tokens` at the output rate plus an input estimate at the input rate, both
  at the model's highest price tier, times every attempt the SDK may make: `1 +
  LLM_MAX_RETRIES`, `sec` L3) and never sends a call whose reserve would push the spend
  over the cap (`BudgetExceededError`, exit 14). After a call it adds the call's actual
  cost plus one attempt's reserve per transport retry the SDK took (`retries_taken`: those
  attempts may have been billed, but only the final one's cost comes back); a call with
  no cost, or a failed one, adds its whole reserve. The plan (cases, max calls, worst case, cap)
  is printed before any request, and nothing is sent without `--yes` (exit 11). Calls are
  sequential.
- **Run**: `run_cases` runs the selected cases one after another in one event loop; with
  `--record`, each case's client is `recordings.record_client` (the guarded writer).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_UP, Decimal
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.llm import factory, pricing
from app.llm.errors import LLMError
from app.llm.types import ImagePart, LLMResult, StructuredRequest, TextPart

if TYPE_CHECKING:
    from app.extraction.extract import ExtractionResult
    from app.extraction.inputs import ParsedDocument
    from app.extraction.pipeline import PipelineSettings
    from app.llm.client import LLMClient
    from evals.cases import LoadedCase

# `--max-cost-usd` above this is a usage error, so a typo like 200 never starts (Q-PR8-4);
# the Anthropic workspace limit is $20 a month (M1-COST).
MAX_COST_CEILING_USD: Final = Decimal(20)
# The input estimate of a reserve: characters per token (generous: English text runs at
# about 4) and tokens per image.
CHARS_PER_TOKEN: Final = 2
TOKENS_PER_IMAGE: Final = 2000
# A case makes at most two calls: the first and the schema retry. Inside one call the SDK
# may re-send up to LLM_MAX_RETRIES times (429/5xx, and 408/409/connection errors, which
# may be billed; a timed-out request is never re-sent, ADR 0011): every reserve covers
# each of those attempts (`sec` L3).
MAX_CALLS_PER_CASE: Final = 2
_MTOK: Final = Decimal(1_000_000)
_MICRO: Final = Decimal("0.000001")


# --- configuration ---------------------------------------------------------------------------


class LiveConfigError(Exception):
    """Live mode can't start. Fixed text and setting names only, never a value."""


@dataclass(frozen=True)
class LiveConfig:
    pipeline: PipelineSettings
    client: LLMClient
    max_retries: int  # the SDK's transport retries per call (LLM_MAX_RETRIES)


def load_settings() -> Settings:
    """The app settings, read as everywhere else (tests replace this)."""
    return Settings()


def live_config() -> LiveConfig:
    """The settings and the provider client for a live run, or `LiveConfigError`.

    Refused (names only): settings that don't validate (their errors hide the input),
    `LLM_PROVIDER` other than `anthropic`, no `LLM_API_KEY`, no extraction or mapping
    model, a model with no price in `app.llm.pricing` (the cost could not be bounded),
    and anything the factory refuses (e.g. an `ANTHROPIC_*` variable the adapter refuses).
    No client is built unless every check passed.
    """
    try:
        settings = load_settings()
    except ValidationError:
        raise LiveConfigError("the settings do not validate") from None
    problems: list[str] = []
    if settings.llm_provider != "anthropic":
        problems.append("LLM_PROVIDER (must be anthropic)")
    key = settings.llm_api_key
    if key is None or not key.get_secret_value().strip():
        problems.append("LLM_API_KEY")
    for name, model in (
        ("LLM_EXTRACTION_MODEL", settings.llm_extraction_model),
        ("LLM_MAPPING_MODEL", settings.llm_mapping_model),
    ):
        if not model:
            problems.append(name)
        elif model not in pricing.PRICES:
            problems.append(f"{name} (no price: the cost can't be bounded)")
    if problems:
        raise LiveConfigError(", ".join(problems))

    from app.extraction.pipeline import pipeline_settings
    from evals.recordings import eval_pipeline

    try:
        pipeline = eval_pipeline(pipeline_settings(settings))
        client = factory.create_llm_client(settings)
    except LLMError as error:
        # Our own fixed text (setting or variable names), never provider text.
        raise LiveConfigError(error.detail or error.code) from None
    return LiveConfig(pipeline=pipeline, client=client, max_retries=settings.llm_max_retries)


# --- cost ------------------------------------------------------------------------------------


class BudgetExceededError(Exception):
    """The next call's reserve would push the spend over the cap: it was not sent."""

    def __init__(self, reserve: Decimal) -> None:
        super().__init__("live budget reached")
        self.reserve = reserve


def estimated_input_tokens(request: StructuredRequest[Any]) -> int:
    """System and content text at `CHARS_PER_TOKEN`, plus `TOKENS_PER_IMAGE` per image."""
    chars = len(request.system) + sum(
        len(part.text) for part in request.content if isinstance(part, TextPart)
    )
    images = sum(1 for part in request.content if isinstance(part, ImagePart))
    return -(-chars // CHARS_PER_TOKEN) + TOKENS_PER_IMAGE * images


def reserve_usd(request: StructuredRequest[Any]) -> Decimal:
    """The most this call may cost: every output token it allows plus the input estimate,
    each at the model's highest price tier, rounded up to a millionth of a dollar. A model
    with no price can't be bounded: its call is never sent."""
    price = pricing.PRICES.get(request.model)
    if price is None:
        raise BudgetExceededError(Decimal(0))
    rates = [price.standard] if price.long_prompt is None else [price.standard, price.long_prompt]
    input_rate = max(rate.input_per_mtok for rate in rates)
    output_rate = max(rate.output_per_mtok for rate in rates)
    total = estimated_input_tokens(request) * input_rate + request.max_output_tokens * output_rate
    return (total / _MTOK).quantize(_MICRO, rounding=ROUND_UP)


def call_reserve_usd(request: StructuredRequest[Any], *, max_retries: int) -> Decimal:
    """The most one `extract()` may cost: one attempt's reserve for the first attempt and
    each SDK transport retry (`sec` L3: a retried attempt may be billed, but only the final
    attempt's cost comes back)."""
    return reserve_usd(request) * (1 + max_retries)


class BudgetedClient:
    """Sends a call only if `spent + reserve <= cap`, one call at a time (D3); the reserve
    covers every attempt the SDK may make (`call_reserve_usd`). After it: `cost_usd +
    retries_taken * reserve_usd(request)`."""

    def __init__(self, inner: LLMClient, cap: Decimal, *, max_retries: int) -> None:
        self._inner = inner
        self.provider = inner.provider
        self.cap = cap
        self.max_retries = max_retries
        self.spent = Decimal(0)
        self.sent = 0

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        reserve = call_reserve_usd(request, max_retries=self.max_retries)
        if self.spent + reserve > self.cap:
            raise BudgetExceededError(reserve)
        self.sent += 1
        try:
            result = await self._inner.extract(request)
        except BaseException:
            # A failed call may still have been billed (a timeout): its reserve counts.
            self.spent += reserve
            raise
        if result.cost_usd is None:
            self.spent += reserve
        else:
            # Only the final attempt's cost comes back: each SDK transport retry before
            # it may also have been billed, at most one attempt's reserve (M1-LIVE-RETRIES).
            self.spent += result.cost_usd + result.retries_taken * reserve_usd(request)
        return result


# --- the plan --------------------------------------------------------------------------------


class _ProbedError(Exception):
    def __init__(self, request: StructuredRequest[Any]) -> None:
        super().__init__("probed")
        self.request = request


class _ProbeClient:
    """Captures a case's first request and stops the pipeline there: nothing is sent."""

    provider = "probe"

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        raise _ProbedError(request)


def first_request(
    parsed: ParsedDocument, pipeline: PipelineSettings
) -> StructuredRequest[Any] | None:
    """The first request the pipeline would send for this document (None: no call)."""
    from app.extraction.pipeline import extract_parsed
    from evals.run import complete

    try:
        complete(extract_parsed(_ProbeClient(), parsed, pipeline))
    except _ProbedError as probed:
        return probed.request
    return None


@dataclass(frozen=True)
class Plan:
    cases: int
    by_input_type: dict[str, int]  # public cases only
    private: int
    max_calls: int
    worst_case_usd: Decimal
    cap_usd: Decimal
    record: bool
    max_retries: int


def make_plan(
    items: Sequence[tuple[LoadedCase, ParsedDocument]],
    pipeline: PipelineSettings,
    cap: Decimal,
    *,
    record: bool,
    max_retries: int,
) -> Plan:
    """Counts and a worst case: every call at its case's first-request reserve with every
    transport retry (`call_reserve_usd`), twice per case (the schema retry). Built without
    sending anything."""
    types: Counter[str] = Counter()
    private = 0
    worst = Decimal(0)
    for item, parsed in items:
        if item.case.private or item.meta is None:
            private += 1
        else:
            types[item.meta.input_type] += 1
        request = first_request(parsed, pipeline)
        if request is not None:
            worst += MAX_CALLS_PER_CASE * call_reserve_usd(request, max_retries=max_retries)
    return Plan(
        cases=len(items),
        by_input_type=dict(sorted(types.items())),
        private=private,
        max_calls=MAX_CALLS_PER_CASE * len(items),
        worst_case_usd=worst,
        cap_usd=cap,
        record=record,
        max_retries=max_retries,
    )


def plan_text(plan: Plan) -> str:
    """Printed before any request: counts and amounts only, never a case name."""
    kinds = ", ".join(f"{kind} {n}" for kind, n in plan.by_input_type.items()) or "none public"
    lines = [
        f"evals: live plan: {plan.cases} case(s) ({kinds}), {plan.private} private",
        f"  at most {plan.max_calls} call(s), {MAX_CALLS_PER_CASE} per case (the schema retry),"
        " one at a time",
        f"  worst case ${plan.worst_case_usd} (every attempt at its reserve,"
        f" {plan.max_retries} transport retries per call), cap ${plan.cap_usd}",
        f"  record: {'yes' if plan.record else 'no'}",
    ]
    if plan.private:
        lines.insert(1, f"  {plan.private} private case(s) will be sent to the provider")
    return "\n".join(lines) + "\n"


# --- the run ---------------------------------------------------------------------------------


async def run_cases(
    items: Sequence[tuple[LoadedCase, ParsedDocument]],
    pipeline: PipelineSettings,
    client: BudgetedClient,
    *,
    record: bool,
    done: list[ExtractionResult],
) -> None:
    """Every case, one after another, each result appended to `done` (a stopped run keeps
    what it finished). `BudgetExceededError`, `ExtractionCallError` (a provider error),
    `RecordRefusedError` and `FileExistsError` (a refused write) are raised as is."""
    from app.extraction.pipeline import extract_parsed
    from evals import recordings

    for item, parsed in items:
        case_client: LLMClient = client
        if record:
            case_client = recordings.record_client(item.case, item.meta, client)
        done.append(await extract_parsed(case_client, parsed, pipeline))
