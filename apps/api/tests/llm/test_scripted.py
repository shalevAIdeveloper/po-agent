"""The scripted fake (M1 PR 15, plan D4): local e2e only, answers by prompt name."""

import io
import json
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from app.config import AppEnv, Settings
from app.llm.errors import LLMError
from app.llm.factory import create_llm_client
from app.llm.fake import FakeLLMClient
from app.llm.scripted import MAX_SCRIPT_BYTES, ScriptedFakeLLMClient, ScriptError, load_script
from app.logging import configure_logging
from tests.llm.helpers import make_request

CANARY = "SCRIPT-CANARY-7f3a"


def _script(tmp_path: Path, content: object, name: str = "script.json") -> Path:
    path = tmp_path / name
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, app_env=AppEnv.LOCAL, **values)  # type: ignore[arg-type]


async def test_answers_by_prompt_name_every_time(tmp_path: Path) -> None:
    answers = load_script(_script(tmp_path, {"extract_po": {"kind": "po", "score": 0.5}}))
    client = ScriptedFakeLLMClient(answers)

    for _ in range(3):
        result = await client.extract(make_request(prompt_version="extract_po/v2"))
        assert result.parsed is not None
        assert result.parsed.model_dump() == {"kind": "po", "score": 0.5}
        assert result.provider == "fake"
        assert result.model == "claude-sonnet-5-5"
        assert (result.input_tokens, result.output_tokens) == (0, 0)


async def test_an_unscripted_prompt_is_a_bad_request(tmp_path: Path) -> None:
    client = ScriptedFakeLLMClient(load_script(_script(tmp_path, {"map_columns": {}})))

    with pytest.raises(LLMError) as raised:
        await client.extract(make_request(prompt_version="extract_po/v2"))

    assert raised.value.code == "llm_bad_request"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ([1, 2], "non-empty JSON object"),
        ({}, "non-empty JSON object"),
        ({"Extract-PO": {}}, "not a prompt name"),
        ({"": {}}, "not a prompt name"),
    ],
)
def test_a_script_of_the_wrong_shape_is_refused(
    tmp_path: Path, content: object, message: str
) -> None:
    with pytest.raises(ScriptError, match=message):
        load_script(_script(tmp_path, content))


def test_errors_name_the_variable_never_the_content(tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text('{"extract_po": "' + CANARY, encoding="utf-8")
    big = tmp_path / "big.json"
    big.write_text(json.dumps({"extract_po": CANARY * (MAX_SCRIPT_BYTES // len(CANARY))}))

    for path, message in (
        (bad, "not valid UTF-8 JSON"),
        (big, "over"),
        (tmp_path / "missing.json", "can't be read"),
    ):
        with pytest.raises(ScriptError) as raised:
            load_script(path)
        text = str(raised.value)
        assert message in text and text.startswith("LLM_FAKE_SCRIPT")
        assert CANARY not in text and str(tmp_path) not in text
        assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_a_script_at_the_cap_is_read(tmp_path: Path) -> None:
    head = '{"extract_po": "'
    path = tmp_path / "cap.json"
    path.write_text(head + "x" * (MAX_SCRIPT_BYTES - len(head) - 2) + '"}', encoding="utf-8")
    assert path.stat().st_size == MAX_SCRIPT_BYTES

    assert set(load_script(path)) == {"extract_po"}


def test_the_client_repr_holds_no_answer(tmp_path: Path) -> None:
    client = ScriptedFakeLLMClient(load_script(_script(tmp_path, {"extract_po": CANARY})))
    assert CANARY not in repr(client)
    assert "extract_po" in repr(client)


def test_the_factory_builds_the_scripted_fake_only_with_a_script(tmp_path: Path) -> None:
    path = _script(tmp_path, {"extract_po": {"kind": "po", "score": 1}})

    scripted = create_llm_client(_settings(llm_provider="fake", llm_fake_script=path))
    plain = create_llm_client(_settings(llm_provider="fake"))

    assert isinstance(scripted, ScriptedFakeLLMClient)
    assert type(plain) is FakeLLMClient


def test_the_script_is_refused_with_a_real_provider(tmp_path: Path) -> None:
    path = _script(tmp_path, {"extract_po": {}})
    with pytest.raises(ValidationError, match="LLM_FAKE_SCRIPT is allowed only"):
        _settings(
            llm_provider="anthropic",
            llm_api_key=SecretStr("sk-ant-x"),
            llm_fake_script=path,
        )


@pytest.mark.parametrize("env", [AppEnv.DEV, AppEnv.PROD])
def test_the_script_never_reaches_a_real_environment(tmp_path: Path, env: AppEnv) -> None:
    # The fake itself is refused there, so a script can't be configured either.
    path = _script(tmp_path, {"extract_po": {}})
    with pytest.raises(ValidationError):
        Settings(_env_file=None, app_env=env, llm_provider="fake", llm_fake_script=path)


async def test_no_log_line_carries_the_script(tmp_path: Path) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    path = _script(tmp_path, {"extract_po": {"kind": "po", "score": 1, "x": CANARY}})
    client = create_llm_client(_settings(llm_provider="fake", llm_fake_script=path))

    result = await client.extract(make_request(prompt_version="extract_po/v2"))

    assert result.outcome == "invalid_output"  # `x` is forbidden by the output model
    assert CANARY not in stream.getvalue()


def test_the_script_cap_is_one_mib() -> None:
    # The cap tests build their files from the constant; pin its value (`qa` T10 L1).
    assert MAX_SCRIPT_BYTES == 1024 * 1024
