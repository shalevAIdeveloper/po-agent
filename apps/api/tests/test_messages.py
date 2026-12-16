"""Every code a document can show has a fixed sentence (M1 PR 14, Q-PR14-8, criterion 13)."""

import inspect
from typing import get_args

import pytest

from app.extraction.inputs.errors import InputErrorCode
from app.extraction.inputs.messages import MESSAGES as INPUT_MESSAGES
from app.messages import MESSAGES, document_error_message
from app.worker.errors import CLASSES, NOT_WORKER_CODES


def test_every_document_code_has_a_sentence_and_nothing_else_does() -> None:
    codes = set(CLASSES) | set(NOT_WORKER_CODES) | set(get_args(InputErrorCode))
    assert set(MESSAGES) == codes


@pytest.mark.parametrize("code", sorted(MESSAGES))
def test_each_sentence_is_fixed_text(code: str) -> None:
    message = MESSAGES[code]
    assert message.strip() == message and message
    assert "{" not in message and "%" not in message and "_" not in message
    assert message.isascii() and message.endswith(".") and message[0].isupper()
    # principle 4: facts only (no price, credit or purchasing advice)
    lowered = message.lower()
    assert not any(word in lowered for word in ("price", "credit", "should buy", "recommend"))


def test_the_input_sentences_are_the_owners_unchanged() -> None:
    for code, sentence in INPUT_MESSAGES.items():
        assert MESSAGES[code] == sentence


def test_the_lookup_takes_only_a_code() -> None:
    assert list(inspect.signature(document_error_message).parameters) == ["code"]
    assert document_error_message(None) is None
    assert document_error_message("source_mismatch") == MESSAGES["source_mismatch"]
    assert document_error_message("not_a_code") == MESSAGES["internal_error"]
