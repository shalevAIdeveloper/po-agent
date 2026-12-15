"""create_app's startup checks (M1 PR 13, D8, Q-PR13-7)."""

import io
import json

import pytest

from app.config import AppEnv, Settings
from app.logging import configure_logging
from app.main import ApiSettingsMissingError, create_app, require_api_settings
from app.secret_guard import StartupRefusedError
from tests.ca import make_ca_pem

PUBLISHABLE_KEY = "sb_publishable_" + "main-canary-value"
SB_SECRET = "sb_" + "secret_" + "main-canary-secret"


def _cloud_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_env": AppEnv.DEV,
        "database_url": "postgresql://u:p@db.example:5432/postgres",
        "database_ca_cert": make_ca_pem(),
        "supabase_url": "https://example.supabase.co",
        "web_origin": "https://app.example.com",
        "supabase_publishable_key": PUBLISHABLE_KEY,
        "extraction_daily_limit_per_org": 137,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def _events(stream: io.StringIO) -> list[dict[str, object]]:
    return [json.loads(line) for line in stream.getvalue().splitlines()]


def test_api_starts_outside_local_with_both_settings() -> None:
    app = create_app(_cloud_settings())

    assert app.state.settings.daily_limit_per_org == 137


def test_api_refuses_to_start_outside_local_without_daily_limit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    settings = _cloud_settings(extraction_daily_limit_per_org=None)

    with pytest.raises(ApiSettingsMissingError) as info:
        require_api_settings(settings)

    assert info.value.variables == ("EXTRACTION_DAILY_LIMIT_PER_ORG",)
    assert "EXTRACTION_DAILY_LIMIT_PER_ORG" in str(info.value)
    out, err = capsys.readouterr()
    logged = stream.getvalue() + out + err
    assert PUBLISHABLE_KEY not in str(info.value) + logged
    assert [(e["event"], e["variables"]) for e in _events(stream)] == [
        ("startup.refused", ["EXTRACTION_DAILY_LIMIT_PER_ORG"])
    ]


def test_api_refuses_to_start_outside_local_without_publishable_key(
    capsys: pytest.CaptureFixture[str],
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    settings = _cloud_settings(supabase_publishable_key=None, extraction_daily_limit_per_org=777)

    with pytest.raises(ApiSettingsMissingError) as info:
        require_api_settings(settings)

    assert info.value.variables == ("SUPABASE_PUBLISHABLE_KEY",)
    out, err = capsys.readouterr()
    assert "777" not in str(info.value) + stream.getvalue() + out + err


@pytest.mark.parametrize("env", [AppEnv.DEV, AppEnv.PROD])
def test_create_app_refuses_without_both_and_names_both(env: AppEnv) -> None:
    settings = _cloud_settings(
        app_env=env, supabase_publishable_key=None, extraction_daily_limit_per_org=None
    )

    with pytest.raises(ApiSettingsMissingError) as info:
        create_app(settings)

    assert info.value.variables == (
        "EXTRACTION_DAILY_LIMIT_PER_ORG",
        "SUPABASE_PUBLISHABLE_KEY",
    )


def test_api_starts_locally_without_either() -> None:
    app = create_app(Settings(_env_file=None, app_env=AppEnv.LOCAL))

    assert app.state.settings.daily_limit_per_org == 200


def test_the_secret_scan_runs_before_the_api_settings_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # P5: the images smoke greps `startup.refused` naming SUPABASE_SECRET_KEY under
    # APP_ENV=prod without the API variables; that holds only if the scan comes first.
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", SB_SECRET)
    settings = _cloud_settings(
        app_env=AppEnv.PROD, supabase_publishable_key=None, extraction_daily_limit_per_org=None
    )

    with pytest.raises(StartupRefusedError) as info:
        create_app(settings)

    assert info.value.variables == ("SUPABASE_SECRET_KEY",)


# ===== M1 PR 14 D2a: the API never holds the secret key outside local =====
def test_the_api_refuses_to_start_on_dev_with_the_secret_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", SB_SECRET)

    with pytest.raises(StartupRefusedError) as info:
        create_app(_cloud_settings())

    assert info.value.variables == ("SUPABASE_SECRET_KEY",)
    assert SB_SECRET not in str(info.value)


def test_the_api_starts_locally_with_the_secret_key_in_a_shared_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_ENV", "local")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", SB_SECRET)

    create_app(Settings(_env_file=None, app_env=AppEnv.LOCAL))
