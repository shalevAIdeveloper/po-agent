from decimal import Decimal

import pytest

from app.llm.pricing import PRICES, cost_usd


def test_sonnet_cost_from_usage() -> None:
    # 12,345 * $2/M + 1,000 * $10/M
    assert cost_usd("claude-sonnet-5-5", 12_345, 1_000) == Decimal("0.034690")


def test_sonnet_has_one_price_for_the_full_context() -> None:
    assert cost_usd("claude-sonnet-5-5", 900_000, 0) == Decimal("1.800000")


@pytest.mark.parametrize(
    ("input_tokens", "expected"),
    [
        # at the threshold: standard ($0.10 / $0.50)
        (100_000, Decimal("0.010500")),
        # over it: the whole request at $0.50 / $2.50
        (100_001, Decimal("0.052501")),
    ],
)
def test_haiku_prices_the_whole_request_by_prompt_length(
    input_tokens: int, expected: Decimal
) -> None:
    assert cost_usd("claude-haiku-5-5", input_tokens, 1_000) == expected


def test_unknown_model_is_none_never_a_guess() -> None:
    assert cost_usd("claude-sonnet-9", 1_000, 1_000) is None


def test_every_tiered_price_has_both_parts() -> None:
    for price in PRICES.values():
        assert (price.long_prompt_over is None) == (price.long_prompt is None)


# ===== reserves (moved from evals/live.py, M1 PR 14 D4) =====
def _request(model: str, *parts: object, max_output_tokens: int = 16000) -> object:
    from app.llm.types import StructuredRequest
    from tests.llm.helpers import Answer

    return StructuredRequest(
        system="s" * 100,
        content=parts,  # type: ignore[arg-type]
        output_model=Answer,
        prompt_version="extract_po/v2",
        schema_version="answer.v1",
        model=model,
        max_output_tokens=max_output_tokens,
    )


def test_the_reserve_of_a_text_request() -> None:
    from app.llm import pricing
    from app.llm.types import TextPart

    request = _request("claude-sonnet-5-5", TextPart("t" * 999))

    # (100 + 999) chars / 2 → 550 tokens at $2/M, plus 16,000 output tokens at $10/M.
    assert pricing.estimated_input_tokens(request) == 550  # type: ignore[arg-type]
    assert pricing.reserve_usd(request) == Decimal("0.161100")  # type: ignore[arg-type]


def test_the_reserve_of_an_image_request_at_the_highest_tier() -> None:
    from app.llm import pricing
    from app.llm.types import TextPart
    from tests.llm.helpers import fake_image

    image = fake_image(b"\x89PNG")
    request = _request(
        "claude-haiku-5-5", TextPart("t" * 100), image, image, max_output_tokens=4000
    )

    assert pricing.estimated_input_tokens(request) == 4100  # type: ignore[arg-type]
    assert pricing.reserve_usd(request) == Decimal("0.012050")  # type: ignore[arg-type]


@pytest.mark.parametrize("max_retries", [0, 1, 2, 5])
def test_a_call_reserve_covers_every_sdk_attempt(max_retries: int) -> None:
    from app.llm import pricing
    from app.llm.types import TextPart

    request = _request("claude-sonnet-5-5", TextPart("t"))
    assert pricing.call_reserve_usd(request, max_retries=max_retries) == (  # type: ignore[arg-type]
        1 + max_retries
    ) * pricing.reserve_usd(request)  # type: ignore[arg-type]


def test_an_unpriced_model_has_no_reserve() -> None:
    from app.llm import pricing
    from app.llm.types import TextPart

    with pytest.raises(pricing.UnpricedModelError):
        pricing.reserve_usd(_request("claude-unpriced-9", TextPart("t")))  # type: ignore[arg-type]
    with pytest.raises(pricing.UnpricedModelError):
        pricing.call_reserve_usd(_request("claude-unpriced-9", TextPart("t")), max_retries=2)  # type: ignore[arg-type]


def test_the_evals_reserve_is_the_same_function() -> None:
    from app.llm import pricing
    from app.llm.types import TextPart
    from evals import live

    request = _request("claude-sonnet-5-5", TextPart("x" * 12345))
    assert live.reserve_usd(request) == pricing.reserve_usd(request)  # type: ignore[arg-type]
    assert live.estimated_input_tokens is pricing.estimated_input_tokens
    assert (live.CHARS_PER_TOKEN, live.TOKENS_PER_IMAGE) == (2, 2000)


def test_non_ascii_text_counts_a_token_per_utf8_byte() -> None:
    # `sec` PR 14 L-2: CJK or emoji can exceed one token per character.
    from app.llm import pricing
    from app.llm.types import TextPart

    def tokens(text: str) -> int:
        # _request's system prompt is 100 ASCII characters: 50 tokens.
        request = _request("claude-sonnet-5-5", TextPart(text))
        return pricing.estimated_input_tokens(request) - 50  # type: ignore[arg-type]

    assert tokens("ab" * 10) == 10
    assert tokens("注文書") == 9  # 3 characters, 9 UTF-8 bytes
    assert tokens("ab😀") == 1 + 4
    assert tokens("") == 0
