"""A scripted fake for local end-to-end runs (M1 PR 15, plan D4): `LLM_FAKE_SCRIPT`.

The worker started by the web e2e uses `LLM_PROVIDER=fake`; without a script its first
call would fail. The script is a JSON object keyed by prompt name (`extract_po`,
`map_columns`); each value is the answer the model "returns" for that prompt, every time.

Kept apart from `app.llm.fake` on purpose (owner decision OD-PR15-3): the replay client
and its cassette loader live there and stay byte-for-byte unchanged, so the evals replay
can't move. Local only: `Settings` refuses the script unless the provider is `fake`, and
`fake` itself is refused outside local and in a deployed image. The script's content is
document-shaped data: it is never logged, and an error names the variable only.
"""

import json
import re
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from pydantic import BaseModel

from app.llm.client import build_result
from app.llm.errors import LLMError
from app.llm.fake import TooLargeError, read_capped
from app.llm.types import LLMResult, StructuredRequest

MAX_SCRIPT_BYTES: Final = 1024 * 1024
_PROMPT_NAME: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")


class ScriptError(ValueError):
    """The script can't be used (fixed text naming the variable only)."""


def load_script(path: Path) -> Mapping[str, str]:
    """The script's answers as JSON text per prompt name, read once and capped."""
    try:
        data = read_capped(path, MAX_SCRIPT_BYTES)
    except TooLargeError:
        raise ScriptError(f"LLM_FAKE_SCRIPT is over {MAX_SCRIPT_BYTES} bytes") from None
    except OSError:
        raise ScriptError("LLM_FAKE_SCRIPT can't be read") from None
    try:
        loaded: Any = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ScriptError("LLM_FAKE_SCRIPT is not valid UTF-8 JSON") from None
    if not isinstance(loaded, dict) or not loaded:
        raise ScriptError("LLM_FAKE_SCRIPT must be a non-empty JSON object")
    answers: dict[str, str] = {}
    for name, answer in loaded.items():
        if not _PROMPT_NAME.fullmatch(name):
            raise ScriptError("LLM_FAKE_SCRIPT has a key that is not a prompt name")
        answers[name] = json.dumps(answer)
    return MappingProxyType(answers)


class ScriptedFakeLLMClient:
    """Answers each request from the script by its prompt name, as often as asked."""

    provider = "fake"

    def __init__(self, answers: Mapping[str, str]) -> None:
        self._answers = answers

    def __repr__(self) -> str:
        # Never the answers: they are document-shaped data.
        return f"ScriptedFakeLLMClient(prompts={sorted(self._answers)})"

    async def extract[T: BaseModel](self, request: StructuredRequest[T]) -> LLMResult[T]:
        name = request.prompt_version.split("/", 1)[0]
        answer = self._answers.get(name)
        if answer is None:
            raise LLMError("llm_bad_request", detail="no scripted answer for this prompt")
        return build_result(
            request,
            provider=self.provider,
            model=request.model,
            raw_output=answer,
            stop_reason="end_turn",
            provider_request_id=None,
            latency_ms=0,
            input_tokens=0,
            output_tokens=0,
        )
