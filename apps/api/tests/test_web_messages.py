"""The web's copies stay equal to the API's sources (M1 PR 15, plan D3, Q-PR15-8).

The upload-refusal sentences for input codes are the owner's (`inputs/messages.py`); the
web keeps a verbatim copy in JSON so it needs no API call to show one.
"""

import json
from pathlib import Path

from app.extraction.inputs.messages import MESSAGES

WEB = Path(__file__).resolve().parents[2] / "web"
INPUT_MESSAGES = WEB / "src" / "lib" / "documents" / "upload-input-messages.json"


def test_the_web_input_sentences_equal_the_owners() -> None:
    copied = json.loads(INPUT_MESSAGES.read_text(encoding="utf-8"))
    assert copied == dict(MESSAGES)
