"""USD per 1M tokens, Anthropic first-party API, standard (non-batch, global routing).

Checked against https://platform.claude.com/docs/en/about-claude/pricing on PRICES_CHECKED.
An unknown model gets `None` (and a warning from the caller), never a guess: tokens are
stored too, so cost can be recomputed when the table is updated.
"""

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, ROUND_UP, Decimal
from typing import Any, Final

from app.llm.types import ImagePart, StructuredRequest, TextPart

PRICES_CHECKED: Final = date(2026, 11, 15)
_MTOK: Final = Decimal(1_000_000)


@dataclass(frozen=True, slots=True)
class Rate:
    input_per_mtok: Decimal
    output_per_mtok: Decimal


@dataclass(frozen=True, slots=True)
class Price:
    standard: Rate
    # Some models price the whole request higher when its prompt is longer than this
    # many input tokens (Haiku 5.5: over 100,000). None = one price for the full context.
    long_prompt_over: int | None = None
    long_prompt: Rate | None = None

    def rate_for(self, input_tokens: int) -> Rate:
        over = self.long_prompt_over
        if over is not None and self.long_prompt is not None and input_tokens > over:
            return self.long_prompt
        return self.standard


PRICES: Final[dict[str, Price]] = {
    "claude-sonnet-5-5": Price(standard=Rate(Decimal("2"), Decimal("10"))),
    "claude-haiku-5-5": Price(
        standard=Rate(Decimal("0.10"), Decimal("0.50")),
        long_prompt_over=100_000,
        long_prompt=Rate(Decimal("0.50"), Decimal("2.50")),
    ),
}


def cost_usd(model: str, input_tokens: int, output_tokens: int) -> Decimal | None:
    """Cost of one call; output tokens include thinking tokens (billed as output)."""
    price = PRICES.get(model)
    if price is None:
        return None
    rate = price.rate_for(input_tokens)
    total = input_tokens * rate.input_per_mtok + output_tokens * rate.output_per_mtok
    return (total / _MTOK).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


# --- reserves (moved from evals/live.py in M1 PR 14, D4; the worker's spend cap uses them) ---

# The input estimate of a reserve: characters per token (generous: English text runs at
# about 4) and tokens per image.
CHARS_PER_TOKEN: Final = 2
TOKENS_PER_IMAGE: Final = 2000
_MICRO: Final = Decimal("0.000001")


class UnpricedModelError(Exception):
    """A model with no price: its call can't be bounded, so it is never sent."""


def estimated_input_tokens(request: StructuredRequest[Any]) -> int:
    """System and content text at `CHARS_PER_TOKEN`, plus `TOKENS_PER_IMAGE` per image."""
    chars = len(request.system) + sum(
        len(part.text) for part in request.content if isinstance(part, TextPart)
    )
    images = sum(1 for part in request.content if isinstance(part, ImagePart))
    return -(-chars // CHARS_PER_TOKEN) + TOKENS_PER_IMAGE * images


def reserve_usd(request: StructuredRequest[Any]) -> Decimal:
    """The most one attempt may cost: every output token it allows plus the input estimate,
    each at the model's highest price tier, rounded up to a millionth of a dollar."""
    price = PRICES.get(request.model)
    if price is None:
        raise UnpricedModelError(request.model)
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
