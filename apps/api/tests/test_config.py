import ssl
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from app import config
from app.config import AppEnv, Settings
from tests.ca import make_ca_pem


def test_local_defaults_need_no_env() -> None:
    settings = Settings(_env_file=None)

    assert settings.app_env is AppEnv.LOCAL
    assert settings.database_url is None


@pytest.mark.parametrize("env", ["dev", "prod"])
def test_cloud_env_fails_fast_when_required_settings_missing(
    env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_ENV", env)

    with pytest.raises(
        ValidationError, match="DATABASE_URL, SUPABASE_URL, WEB_ORIGIN, DATABASE_CA_CERT"
    ):
        Settings(_env_file=None)


def _cloud_env(monkeypatch: pytest.MonkeyPatch, env: str = "prod") -> None:
    monkeypatch.setenv("APP_ENV", env)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example:5432/postgres")
    monkeypatch.setenv("DATABASE_CA_CERT", make_ca_pem())
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("WEB_ORIGIN", "https://app.example.com")


def test_cloud_env_accepts_complete_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _cloud_env(monkeypatch)

    settings = Settings(_env_file=None)

    assert settings.app_env is AppEnv.PROD
    assert settings.jwt_issuer == "https://example.supabase.co/auth/v1"
    assert settings.jwks_url == "https://example.supabase.co/auth/v1/.well-known/jwks.json"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.supabase.co/",
        "example.supabase.co",
        "https://h/auth/v1",
        "https://h.example?x=1",
        "https://h.example#frag",
        "https://user@h.example",
        "https://evil.example\\@h.example",
        "https://h.example.",
        "https://..",
        "https://a..b",
        "https://-h.example",
        "https://h.example:99999",
        "https://h.example:65536",
        "https://h.example:0",
        "https://h.example:00000",
        "HTTPS://h.example",
    ],
)
def test_supabase_url_must_be_a_bare_origin(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, supabase_url=url)


@pytest.mark.parametrize("field", ["SUPABASE_URL", "WEB_ORIGIN"])
def test_cloud_env_requires_https(monkeypatch: pytest.MonkeyPatch, field: str) -> None:
    _cloud_env(monkeypatch, "dev")
    monkeypatch.setenv(field, "http://plain.example.com")

    with pytest.raises(ValidationError, match=f"https is required outside local for: {field}"):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "url", ["http://localhost:3000", "https://abc-123.supabase.co", "http://127.0.0.1:65535"]
)
def test_valid_origins_are_accepted(url: str) -> None:
    assert Settings(_env_file=None, web_origin=url).web_origin == url


def test_local_allows_plain_http() -> None:
    settings = Settings(_env_file=None, supabase_url="http://127.0.0.1:54321")

    assert settings.jwt_issuer == "http://127.0.0.1:54321/auth/v1"


def test_log_level_is_validated() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, log_level="verbose")  # type: ignore[arg-type]


def test_database_url_is_hidden_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:supersecret@db.example:5432/postgres")

    settings = Settings(_env_file=None)

    assert "supersecret" not in repr(settings)


def test_config_error_does_not_echo_secret_values(monkeypatch: pytest.MonkeyPatch) -> None:
    # Short URL on purpose: pydantic only truncates long inputs, so this one would be shown.
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("DATABASE_URL", "postgres://u:pw-XYZ@h/d")

    with pytest.raises(ValidationError) as excinfo:
        Settings(_env_file=None)

    assert "SUPABASE_URL" in str(excinfo.value)
    assert "pw-XYZ" not in str(excinfo.value)


def test_empty_env_var_counts_as_missing_in_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("DATABASE_URL", "")
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")

    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(_env_file=None)


def test_empty_value_in_env_file_counts_as_missing_in_prod(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    # Same shape as .env.example: keys present, values empty.
    env_file.write_text("APP_ENV=prod\nDATABASE_URL=\nSUPABASE_URL=\n", encoding="utf-8")

    with pytest.raises(ValidationError, match="DATABASE_URL, SUPABASE_URL"):
        Settings(_env_file=env_file)


def test_whitespace_only_value_counts_as_missing_in_prod() -> None:
    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(
            _env_file=None,
            app_env=AppEnv.PROD,
            database_url=SecretStr("   "),
            supabase_url="https://example.supabase.co",
        )


def test_env_files_are_found_from_the_package_not_the_cwd() -> None:
    api_dir = Path(config.__file__).resolve().parents[1]

    expected = (api_dir.parent.parent / ".env", api_dir / ".env")
    assert expected == config.ENV_FILES


def test_env_file_is_read_locally(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("LOG_LEVEL=DEBUG\n", encoding="utf-8")

    assert Settings(_env_file=env_file).log_level == "DEBUG"


@pytest.mark.parametrize("env", ["dev", "prod", " Dev "])
def test_env_file_is_ignored_when_deployed(
    env: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # L4: a .env baked into an image must not override or fill deployed settings.
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LOG_LEVEL=DEBUG\nDATABASE_URL=postgresql://u:p@baked.example/postgres\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("APP_ENV", env.strip().lower())
    monkeypatch.setenv("SUPABASE_URL", "https://example.supabase.co")
    monkeypatch.setenv("WEB_ORIGIN", "https://app.example.com")

    with pytest.raises(ValidationError, match="DATABASE_URL"):
        Settings(_env_file=env_file)

    monkeypatch.setenv("APP_ENV", env)
    assert not config.reads_env_files()


@pytest.mark.parametrize("mode", ["disable", "allow", "prefer", "PREFER"])
def test_cloud_env_rejects_weak_sslmode(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _cloud_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://u:pw-XYZ@db.example/postgres?sslmode={mode}")

    expected = f"sslmode={mode.lower()} would allow plain text"
    with pytest.raises(ValidationError, match=expected) as excinfo:
        Settings(_env_file=None)
    assert "pw-XYZ" not in str(excinfo.value)


def test_url_encoded_weak_sslmode_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # `ssl%6Dode` decodes to `sslmode` (0.5c `sec` L1).
    _cloud_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db.example/postgres?ssl%6Dode=disable")

    with pytest.raises(ValidationError, match="sslmode=disable would allow plain text"):
        Settings(_env_file=None)


@pytest.mark.parametrize(
    "query", ["?SSLMODE=require", "?sslnegotiation=direct", "?application_name=po-api"]
)
def test_tls_options_and_allowed_params_are_accepted(
    query: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cloud_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@db.example/postgres{query}")

    assert Settings(_env_file=None).database_url is not None


@pytest.mark.parametrize("query", ["?statement_cache_size=0", "?foo=1", "?pw-XYZ=1"])
def test_unknown_db_url_params_are_rejected_at_startup(
    query: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # They would reach asyncpg.connect() as unknown keywords and fail at the first query,
    # after /health already reported the deploy healthy (0.5c `sec` L1).
    _cloud_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@db.example/postgres{query}")

    with pytest.raises(ValidationError, match="query parameter that is not allowed") as excinfo:
        Settings(_env_file=None)
    assert "pw-XYZ" not in str(excinfo.value)


@pytest.mark.parametrize("marker", [("PO_DEPLOYED", "1"), ("RAILWAY_ENVIRONMENT_ID", "abc")])
@pytest.mark.parametrize("app_env", ["", "local", None])
def test_deployed_process_refuses_local(
    marker: tuple[str, str], app_env: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An empty APP_ENV falls back to local, which would turn TLS and docs hiding off
    # (0.5c `sec` M1).
    monkeypatch.setenv(*marker)
    if app_env is not None:
        monkeypatch.setenv("APP_ENV", app_env)

    with pytest.raises(ValidationError, match="APP_ENV must be dev or prod in a deployed image"):
        Settings(_env_file=None)
    assert not config.reads_env_files()


def test_deployed_process_accepts_cloud_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PO_DEPLOYED", "1")
    _cloud_env(monkeypatch, "dev")

    assert Settings(_env_file=None).app_env is AppEnv.DEV


@pytest.mark.parametrize("mode", ["require", "verify-ca", "verify-full"])
def test_cloud_env_accepts_strict_sslmode(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _cloud_env(monkeypatch)
    monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@db.example/postgres?sslmode={mode}")

    assert Settings(_env_file=None).database_url is not None


@pytest.mark.parametrize(
    "pem", ["not a cert", "-----BEGIN CERTIFICATE-----\ngarbage\n-----END CERTIFICATE-----\n"]
)
def test_cloud_env_rejects_invalid_ca_cert(pem: str, monkeypatch: pytest.MonkeyPatch) -> None:
    _cloud_env(monkeypatch)
    monkeypatch.setenv("DATABASE_CA_CERT", pem)

    with pytest.raises(ValidationError, match="DATABASE_CA_CERT is not a valid PEM certificate"):
        Settings(_env_file=None)


def test_database_tls_is_verify_full_outside_local(monkeypatch: pytest.MonkeyPatch) -> None:
    _cloud_env(monkeypatch, "dev")

    context = config.database_ssl_context(Settings(_env_file=None))

    assert context is not None
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert context.check_hostname is True
    assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_database_tls_is_off_locally() -> None:
    assert config.database_ssl_context(Settings(_env_file=None)) is None


def test_poll_interval_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, worker_poll_interval_seconds=0)


# ===== worker: kill switch and lease (ADR 0013, M1 PR 12) =====
def test_extraction_is_off_and_the_lease_is_25_minutes_by_default() -> None:
    settings = Settings(_env_file=None)

    assert settings.extraction_enabled is False
    assert settings.worker_lease_seconds == 1500


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("false", False),
        ("False", False),
        ("0", False),
        ("no", False),
        ("off", False),
        ("", False),  # env_ignore_empty: the default
        ("true", True),
        ("1", True),
        ("yes", True),
        ("on", True),
    ],
)
def test_extraction_enabled_reads_booleans(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: bool
) -> None:
    monkeypatch.setenv("EXTRACTION_ENABLED", value)

    assert Settings(_env_file=None).extraction_enabled is expected


def test_extraction_enabled_refuses_a_non_boolean_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EXTRACTION_ENABLED", "flase-canary")

    with pytest.raises(ValidationError, match="extraction_enabled") as excinfo:
        Settings(_env_file=None)

    assert "canary" not in str(excinfo.value)


def test_the_lease_floor_is_adr_0013s_formula() -> None:
    # PARSE_TIMEOUT_SECONDS + 15 + 2 x (LLM_TIMEOUT_SECONDS + 60) + 60
    assert config.PARSE_TIMEOUT_SECONDS == 60
    assert config.worker_lease_floor(600) == 60 + 15 + 2 * (600 + 60) + 60 == 1455
    assert config.worker_lease_floor(900) == 2055


@pytest.mark.parametrize("lease", [1500, 7200])
def test_the_lease_accepts_claim_jobs_bounds(lease: int) -> None:
    assert Settings(_env_file=None, worker_lease_seconds=lease).worker_lease_seconds == lease


@pytest.mark.parametrize("lease", [1499, 7201, 0, -1])
def test_the_lease_refuses_what_claim_job_would_clamp(lease: int) -> None:
    with pytest.raises(ValidationError, match="WORKER_LEASE_SECONDS must be between 1500 and 7200"):
        Settings(_env_file=None, worker_lease_seconds=lease)


def test_the_lease_must_cover_one_full_run() -> None:
    # LLM_TIMEOUT_SECONDS 900: the floor is 2055, above claim_job's minimum.
    with pytest.raises(ValidationError, match="WORKER_LEASE_SECONDS must be at least 2055"):
        Settings(_env_file=None, llm_timeout_seconds=900, worker_lease_seconds=2054)

    assert (
        Settings(
            _env_file=None, llm_timeout_seconds=900, worker_lease_seconds=2055
        ).worker_lease_seconds
        == 2055
    )


def test_a_bad_lease_from_the_environment_is_named_not_echoed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("WORKER_LEASE_SECONDS", "123456789")

    with pytest.raises(ValidationError, match="WORKER_LEASE_SECONDS") as excinfo:
        Settings(_env_file=None)

    assert "123456789" not in str(excinfo.value)


# ===== D8 (M1 PR 13): the API's upload settings =====
PUBLISHABLE_KEY = "sb_publishable_" + "AbC-123_xyz"


def test_local_default_daily_limit_200() -> None:
    settings = Settings(_env_file=None)

    assert settings.extraction_daily_limit_per_org is None
    assert settings.daily_limit_per_org == 200


@pytest.mark.parametrize("limit", [1, 200, 1000])
def test_daily_limit_bounds_1_to_1000(limit: int) -> None:
    settings = Settings(_env_file=None, extraction_daily_limit_per_org=limit)

    assert settings.daily_limit_per_org == limit


@pytest.mark.parametrize("limit", ["0", "-1", "1001", "99999", "abc"])
def test_daily_limit_outside_1_to_1000_is_refused_without_echoing(
    limit: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXTRACTION_DAILY_LIMIT_PER_ORG", limit)

    with pytest.raises(ValidationError, match="extraction_daily_limit_per_org") as excinfo:
        Settings(_env_file=None)

    assert f"input_value='{limit}'" not in str(excinfo.value)
    assert f"input_value={limit}" not in str(excinfo.value)


def test_publishable_key_pattern() -> None:
    assert (
        Settings(_env_file=None, supabase_publishable_key=PUBLISHABLE_KEY).supabase_publishable_key
        == PUBLISHABLE_KEY
    )


@pytest.mark.parametrize(
    "value",
    [
        "sb_secret_abc",
        "sb_publishable_",
        "sb_publishable_ab c",
        "sb_publishable_abc\n",
        "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYW5vbiJ9.sig",
        " sb_publishable_abc",
    ],
)
def test_publishable_key_pattern_refuses_other_values(value: str) -> None:
    with pytest.raises(ValidationError, match="supabase_publishable_key"):
        Settings(_env_file=None, supabase_publishable_key=value)


def test_the_daily_limit_has_no_default_outside_local(monkeypatch: pytest.MonkeyPatch) -> None:
    _cloud_env(monkeypatch)
    settings = Settings(_env_file=None)

    with pytest.raises(RuntimeError, match="EXTRACTION_DAILY_LIMIT_PER_ORG"):
        _ = settings.daily_limit_per_org


def test_worker_starts_without_api_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings is shared with the worker, which has neither variable (Q-PR13-7): it must
    # load outside local without them; only the API's create_app requires them.
    from app.worker import __main__ as worker_entry

    _cloud_env(monkeypatch)

    settings = Settings(_env_file=None)

    assert settings.supabase_publishable_key is None
    assert settings.extraction_daily_limit_per_org is None
    assert not hasattr(worker_entry, "require_api_settings")


# ===== M1 PR 14: the worker's settings (Q-PR14-6, Q-PR14-9, D2) =====
SB_SECRET_SHAPE = "sb_" + "secret_" + "config-canary-Zq9"


def _worker(**overrides: object) -> Settings:
    from decimal import Decimal

    values: dict[str, object] = {
        "extraction_daily_cost_limit_usd": Decimal("5"),
        "supabase_url": "http://127.0.0.1:54321",
        "supabase_secret_key": SB_SECRET_SHAPE,
        "llm_api_key": "k",
        "llm_extraction_model": "claude-sonnet-5-5",
        "llm_mapping_model": "claude-haiku-5-5",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", ["0.000001", "5", "50"])
def test_the_cost_limit_accepts_its_range(value: str) -> None:
    from decimal import Decimal

    assert _worker(extraction_daily_cost_limit_usd=value).extraction_daily_cost_limit_usd == (
        Decimal(value)
    )


@pytest.mark.parametrize("value", ["0", "-1", "50.000001", "500", "nan", "abc"])
def test_the_cost_limit_refuses_outside_its_range(value: str) -> None:
    with pytest.raises(ValidationError):
        _worker(extraction_daily_cost_limit_usd=value)


@pytest.mark.parametrize("value", ["sb_publishable_x", "eyJabc.def.ghi", "sb_secret_!!bad", "x y"])
def test_the_secret_key_must_be_an_sb_secret_key_and_is_never_echoed(value: str) -> None:
    with pytest.raises(ValidationError) as info:
        _worker(supabase_secret_key=value)
    assert value not in str(info.value)


def test_a_complete_worker_configuration_misses_nothing() -> None:
    from app.config import missing_worker_settings

    assert missing_worker_settings(_worker()) == ()
    assert SB_SECRET_SHAPE not in repr(_worker())


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"extraction_daily_cost_limit_usd": None}, ("EXTRACTION_DAILY_COST_LIMIT_USD",)),
        ({"supabase_url": None}, ("SUPABASE_URL",)),
        ({"supabase_secret_key": None}, ("SUPABASE_SECRET_KEY",)),
        ({"llm_api_key": None}, ("LLM_API_KEY",)),
        ({"llm_api_key": "  "}, ("LLM_API_KEY",)),
        ({"llm_extraction_model": None}, ("LLM_EXTRACTION_MODEL",)),
        ({"llm_mapping_model": None}, ("LLM_MAPPING_MODEL",)),
        ({"llm_mapping_model": "claude-unpriced-9"}, ("LLM_MAPPING_MODEL (no price)",)),
        (
            {"supabase_secret_key": None, "extraction_daily_cost_limit_usd": None},
            ("EXTRACTION_DAILY_COST_LIMIT_USD", "SUPABASE_SECRET_KEY"),
        ),
    ],
)
def test_each_missing_worker_setting_is_named(
    overrides: dict[str, object], expected: tuple[str, ...]
) -> None:
    from app.config import missing_worker_settings

    assert missing_worker_settings(_worker(**overrides)) == expected


def test_the_fake_provider_needs_no_key() -> None:
    from app.config import missing_worker_settings

    assert missing_worker_settings(_worker(llm_provider="fake", llm_api_key=None)) == ()


# ===== OD-PR15-2: a local worker calls a real provider only with ALLOW_LIVE_LLM=1 =====
def test_a_local_real_provider_is_refused_without_the_flag() -> None:
    from app.config import live_llm_refused

    assert live_llm_refused(_worker(app_env=AppEnv.LOCAL)) is True
    assert live_llm_refused(_worker(app_env=AppEnv.LOCAL, allow_live_llm=False)) is True


def test_the_flag_allows_a_local_real_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import live_llm_refused

    monkeypatch.setenv("ALLOW_LIVE_LLM", "1")
    assert live_llm_refused(_worker(app_env=AppEnv.LOCAL)) is False


def test_the_fake_never_needs_the_flag() -> None:
    from app.config import live_llm_refused

    assert live_llm_refused(_worker(app_env=AppEnv.LOCAL, llm_provider="fake")) is False


@pytest.mark.parametrize("env", ["dev", "prod"])
@pytest.mark.parametrize("flag", [False, True])
def test_the_flag_has_no_effect_outside_local(
    monkeypatch: pytest.MonkeyPatch, env: str, flag: bool
) -> None:
    from app.config import live_llm_refused

    _cloud_env(monkeypatch, env)
    settings = _worker(allow_live_llm=flag, supabase_url="https://example.supabase.co")
    assert settings.llm_provider == "anthropic"
    assert live_llm_refused(settings) is False


def test_the_flag_is_off_by_default() -> None:
    assert Settings(_env_file=None).allow_live_llm is False
