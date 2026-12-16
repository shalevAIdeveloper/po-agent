"""The literals `.railway/railway.ts` declares pass the real `Settings` checks (M1 PR 16a T3).

`railway.test.ts` pins the values and which service holds them; this file runs the same
values through `app/config.py`'s validators, so a bound changed on either side fails CI
before a deploy would refuse to start. The constants are read from the TypeScript source
with strict patterns: each must occur exactly once, with exactly the expected keys.
"""

import re
from pathlib import Path
from typing import Final

import pytest
from pydantic import SecretStr, ValidationError

from app.config import COST_LIMIT_MAX_USD, DAILY_LIMIT_MAX, Settings, missing_worker_settings
from app.llm.pricing import PRICES

RAILWAY_TS: Final = Path(__file__).resolve().parents[3] / ".railway" / "railway.ts"
_CONST: Final = r"^const {name} = \{{ (?P<body>[^{{}}\n]*) \}};$"
_PAIR: Final = re.compile(r'^(?P<key>[A-Za-z]+): "(?P<value>[^"\\]*)"$')


def _const(name: str) -> dict[str, str]:
    source = RAILWAY_TS.read_text(encoding="utf-8")
    matches = re.findall(_CONST.format(name=re.escape(name)), source, flags=re.MULTILINE)
    assert len(matches) == 1, f"{name} must be declared exactly once on one line"
    pairs: dict[str, str] = {}
    for part in matches[0].split(", "):
        match = _PAIR.fullmatch(part)
        assert match, f"{name}: unexpected entry"
        pairs[match["key"]] = match["value"]
    return pairs


@pytest.fixture(scope="module")
def guards() -> dict[str, str]:
    values = _const("COST_GUARDS")
    assert set(values) == {"dailyCostLimitUsd", "dailyUploadsPerOrg"}
    return values


@pytest.fixture(scope="module")
def extraction() -> dict[str, str]:
    values = _const("LLM_EXTRACTION_SETTINGS")
    assert set(values) == {"effort", "maxOutputTokens"}
    return values


@pytest.fixture(scope="module")
def models() -> dict[str, str]:
    values = _const("LLM_MODELS")
    assert set(values) == {"extraction", "mapping"}
    return values


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, app_env="local", **values)  # type: ignore[arg-type]


def test_the_spend_cap_is_a_valid_worker_setting(guards: dict[str, str]) -> None:
    settings = _settings(extraction_daily_cost_limit_usd=guards["dailyCostLimitUsd"])
    cap = settings.extraction_daily_cost_limit_usd
    assert cap is not None and 0 < cap <= COST_LIMIT_MAX_USD


def test_the_upload_cap_is_a_valid_api_setting(guards: dict[str, str]) -> None:
    settings = _settings(extraction_daily_limit_per_org=guards["dailyUploadsPerOrg"])
    assert settings.extraction_daily_limit_per_org == int(guards["dailyUploadsPerOrg"])
    assert settings.extraction_daily_limit_per_org <= DAILY_LIMIT_MAX


def test_effort_and_max_tokens_are_valid_and_the_lease_default_still_fits(
    extraction: dict[str, str],
) -> None:
    # The lease is not declared (Q-PR16a-2): the default must accept these values.
    settings = _settings(
        llm_effort=extraction["effort"], llm_max_output_tokens=extraction["maxOutputTokens"]
    )
    assert settings.llm_effort == extraction["effort"]
    assert settings.llm_max_output_tokens == int(extraction["maxOutputTokens"])


def test_both_models_are_priced(models: dict[str, str]) -> None:
    # An unpriced model makes an enabled worker exit 7 (missing_worker_settings).
    assert {models["extraction"], models["mapping"]} <= set(PRICES)


def test_the_iac_values_plus_the_owners_secrets_leave_nothing_missing(
    guards: dict[str, str], extraction: dict[str, str], models: dict[str, str]
) -> None:
    """With the declared values and the three preserve() secrets set, an enabled worker
    would start: nothing in `missing_worker_settings`."""
    settings = _settings(
        extraction_enabled=True,
        extraction_daily_cost_limit_usd=guards["dailyCostLimitUsd"],
        supabase_url="https://example.supabase.co",
        supabase_secret_key=SecretStr("sb_secret_placeholder_not_a_key"),
        llm_api_key=SecretStr("placeholder-not-a-key"),
        llm_provider="anthropic",
        llm_extraction_model=models["extraction"],
        llm_mapping_model=models["mapping"],
        llm_effort=extraction["effort"],
        llm_max_output_tokens=extraction["maxOutputTokens"],
    )
    assert missing_worker_settings(settings) == ()


@pytest.mark.parametrize("value", ["0", "50.01", "-1", "five"])
def test_the_bounds_this_file_relies_on_refuse_bad_spend_caps(value: str) -> None:
    with pytest.raises(ValidationError):
        _settings(extraction_daily_cost_limit_usd=value)


@pytest.mark.parametrize("value", ["0", "1001", "2.5"])
def test_the_bounds_this_file_relies_on_refuse_bad_upload_caps(value: str) -> None:
    with pytest.raises(ValidationError):
        _settings(extraction_daily_limit_per_org=value)
