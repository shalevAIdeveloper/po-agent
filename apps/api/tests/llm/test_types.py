from dataclasses import replace

import pytest

from app.llm.types import ImagePart, LLMResult, TextPart
from tests.llm.helpers import PO_TEXT, Answer, make_request


def test_fingerprint_is_stable() -> None:
    assert make_request().fingerprint() == make_request().fingerprint()
    assert len(make_request().fingerprint()) == 64


@pytest.mark.parametrize(
    "change",
    [
        {"prompt_version": "extract_po/v2"},
        {"schema_version": "answer.v2"},
        {"model": "claude-haiku-5-5"},
        {"effort": "high"},
        {"max_output_tokens": 2000},
        {"system": "another prompt"},
        {"content": (TextPart(PO_TEXT + " "),)},
        {"content": (ImagePart(data=b"a", media_type="image/png"),)},
    ],
)
def test_everything_that_decides_the_output_changes_the_fingerprint(
    change: dict[str, object],
) -> None:
    base = make_request()
    assert replace(base, **change).fingerprint() != base.fingerprint()  # type: ignore[arg-type]


def test_schema_edit_without_a_version_bump_changes_the_fingerprint() -> None:
    # `sec` L5: replay must never answer for an edited schema under the same label.
    class AnswerEdited(Answer):
        note: str | None = None

    base = make_request()
    assert replace(base, output_model=AnswerEdited).fingerprint() != base.fingerprint()


def test_image_bytes_change_the_fingerprint() -> None:
    a = make_request(content=(ImagePart(data=b"one", media_type="image/png"),))
    b = make_request(content=(ImagePart(data=b"two", media_type="image/png"),))
    assert a.fingerprint() != b.fingerprint()


def test_repr_does_not_include_prompt_content_or_image_bytes() -> None:
    request = make_request(content=(TextPart(PO_TEXT), ImagePart(b"IMGBYTES", "image/png")))
    assert PO_TEXT not in repr(request)
    assert "IMGBYTES" not in repr(request)
    assert "SYSTEM-PROMPT-MARKER" not in repr(request)


def test_an_llm_result_built_without_retries_taken_has_none() -> None:
    # The field's own default (not only `build_result`'s): any direct construction, e.g. a
    # test builder or a later `llm_calls` reader, must not invent billed retries.
    result: LLMResult[Answer] = LLMResult(
        outcome="ok",
        parsed=None,
        validation_errors=(),
        raw_output=None,
        provider="fake",
        model="m",
        provider_request_id=None,
        stop_reason="end_turn",
        latency_ms=0,
        input_tokens=0,
        output_tokens=0,
        cost_usd=None,
    )
    assert result.retries_taken == 0


def _result_with_retries(retries_taken: int) -> LLMResult[Answer]:
    return LLMResult(
        outcome="ok",
        parsed=None,
        validation_errors=(),
        raw_output=None,
        provider="fake",
        model="m",
        provider_request_id=None,
        stop_reason="end_turn",
        latency_ms=0,
        input_tokens=0,
        output_tokens=0,
        cost_usd=None,
        retries_taken=retries_taken,
    )


@pytest.mark.parametrize("retries_taken", [-1, -5])
def test_a_negative_retries_taken_is_refused(retries_taken: int) -> None:
    # `sec` L1 (PR 9a): a negative count would lower the live budget's charge.
    with pytest.raises(ValueError, match="retries_taken"):
        _result_with_retries(retries_taken)


@pytest.mark.parametrize("retries_taken", [0, 1, 3])
def test_zero_and_positive_retries_taken_are_accepted(retries_taken: int) -> None:
    assert _result_with_retries(retries_taken).retries_taken == retries_taken


def test_replace_with_a_negative_retries_taken_is_refused() -> None:
    # `dataclasses.replace` builds a new instance, so the check covers it too.
    with pytest.raises(ValueError, match="retries_taken"):
        replace(_result_with_retries(0), retries_taken=-1)
