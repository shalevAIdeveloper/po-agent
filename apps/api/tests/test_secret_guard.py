"""P4 startup scan (ADR 0013 "Worker read and write", plan D5, Q-PR11-6).

Under APP_ENV=prod, startup refuses a SUPABASE_SECRET_KEY variable and any environment
value that carries an `sb_secret_` key or a service_role / supabase_admin JWT, anywhere in
the value. The error names the variable, never the value.
"""

import base64
import io
import json
import time

import pytest
import structlog

from app.config import AppEnv
from app.logging import configure_logging
from app.secret_guard import (
    API_REFUSES_IN,
    WORKER_REFUSES_IN,
    StartupRefusedError,
    app_env_from_environ,
    enforce_no_admin_secrets,
    refuse_admin_secrets,
)

# Built at run time so no key-shaped literal sits in the repository.
SB_SECRET = "sb_" + "secret_" + "Zq9xK2vL7mN4pR8tW1yB3c"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def jwt(role: str, *, extra: dict[str, object] | None = None) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(json.dumps({"iss": "supabase-demo", "role": role, **(extra or {})}).encode())
    return f"{header}.{payload}.c2lnbmF0dXJlLW5vdC1jaGVja2Vk"


SERVICE_JWT = jwt("service_role")
ADMIN_JWT = jwt("supabase_admin")
ANON_JWT = jwt("anon")


def refused_names(environ: dict[str, str]) -> tuple[str, ...]:
    with pytest.raises(StartupRefusedError) as info:
        refuse_admin_secrets(environ, AppEnv.PROD)
    return info.value.variables


# ===== refusals =====
@pytest.mark.parametrize("value", ["", "anything", SB_SECRET])
def test_secret_key_variable_is_refused_even_empty(value: str) -> None:
    assert refused_names({"SUPABASE_SECRET_KEY": value}) == ("SUPABASE_SECRET_KEY",)


def test_secret_key_variable_name_is_matched_case_insensitively() -> None:
    # pydantic-settings reads env names case-insensitively, so the scan does too.
    assert refused_names({"supabase_secret_key": "x"}) == ("supabase_secret_key",)


@pytest.mark.parametrize(
    "value",
    [
        SB_SECRET,
        f"postgresql://u:{SB_SECRET}@db.example.test:5432/postgres",
        f"Bearer {SB_SECRET}",
        SB_SECRET.upper(),
    ],
    ids=["whole", "in-url", "bearer", "upper-case"],
)
def test_sb_secret_anywhere_in_a_value_is_refused(value: str) -> None:
    assert refused_names({"SOME_VAR": value}) == ("SOME_VAR",)


@pytest.mark.parametrize("token", [SERVICE_JWT, ADMIN_JWT], ids=["service_role", "supabase_admin"])
@pytest.mark.parametrize(
    "template",
    ["{t}", "Bearer {t}", "https://x.example.test/?apikey={t}&a=1", "prefix.with.dots.{t}"],
    ids=["whole", "bearer", "in-url", "after-dots"],
)
def test_admin_jwt_anywhere_in_a_value_is_refused(token: str, template: str) -> None:
    assert refused_names({"LEGACY_KEY": template.format(t=token)}) == ("LEGACY_KEY",)


def test_every_offending_variable_is_named_sorted() -> None:
    names = refused_names(
        {"B_VAR": SERVICE_JWT, "A_VAR": SB_SECRET, "SUPABASE_SECRET_KEY": "", "OK": "fine"}
    )
    assert names == ("A_VAR", "B_VAR", "SUPABASE_SECRET_KEY")


@pytest.mark.parametrize(
    "name", ["JWT_SECRET", "SUPABASE_JWT_SECRET", "supabase_jwt_secret", "GOTRUE_Jwt_Secret"]
)
@pytest.mark.parametrize("value", ["", "a-legacy-signing-value"])
def test_a_jwt_signing_secret_variable_is_refused_by_name(name: str, value: str) -> None:
    # The legacy signing secret can mint a service_role token; its value has no shape.
    with pytest.raises(StartupRefusedError) as info:
        refuse_admin_secrets({name: value}, AppEnv.PROD)
    assert info.value.variables == (name,)
    if value:
        assert value not in str(info.value) + repr(info.value)


@pytest.mark.parametrize("name", ["MYJWT_SECRET", "JWT_SECRET_NAME", "JWT_SECRETS", "JWT"])
def test_names_that_only_resemble_a_jwt_secret_pass(name: str) -> None:
    refuse_admin_secrets({name: "x"}, AppEnv.PROD)


# ===== not refused =====
@pytest.mark.parametrize(
    "value",
    [
        ANON_JWT,
        jwt("authenticated"),
        "eyJhbGciOiJIUzI1NiJ9.not-base64-json.sig",
        "eyJ!!!.eyJ@@@.x",
        "a.b.c",
        "eyJx.eyJ.sig",
        jwt("service_role").replace(".", " "),
        _b64(b'{"role":"service_role"}') + ".only-two-parts",
        "x." + _b64(b'{"role": ["service_role"]}') + ".s",
        "x." + _b64(b'{"a":' + b"[" * 5000 + b"]" * 5000 + b"}") + ".s",
        "x." + _b64(json.dumps({"role": "service_role", "pad": "a" * 20000}).encode()) + ".s",
        "db.abc.supabase.co",
        "sb_publishable_ACJWlzQHlZjBrEguHvfOxg",
    ],
    ids=[
        "anon-jwt",
        "authenticated-jwt",
        "eyJ-not-json",
        "malformed-base64",
        "plain-dots",
        "empty-payload",
        "split-by-spaces",
        "two-parts",
        "role-not-a-string",
        "deeply-nested",
        "payload-over-cap",
        "hostname",
        "publishable-key",
    ],
)
def test_harmless_values_pass(value: str) -> None:
    refuse_admin_secrets({"VALUE": value}, AppEnv.PROD)


def test_a_one_megabyte_value_is_scanned_in_bounded_time() -> None:
    big = ("e." * 262_144) + ("a" * 476_000)
    assert len(big) > 1_000_000
    started = time.monotonic()
    refuse_admin_secrets({"BIG": big}, AppEnv.PROD)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("app_env", [AppEnv.LOCAL, AppEnv.DEV])
def test_no_op_outside_prod(app_env: AppEnv) -> None:
    refuse_admin_secrets(
        {"SUPABASE_SECRET_KEY": SB_SECRET, "X": SERVICE_JWT, "Y": SB_SECRET}, app_env
    )


# ===== APP_ENV from the environment (the scan runs before Settings) =====
@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"APP_ENV": "prod"}, AppEnv.PROD),
        ({"APP_ENV": " PROD "}, AppEnv.PROD),
        ({"app_env": "prod"}, AppEnv.PROD),
        ({"APP_ENV": "dev"}, AppEnv.DEV),
        ({"APP_ENV": "local"}, AppEnv.LOCAL),
        ({}, AppEnv.LOCAL),
        ({"APP_ENV": "staging"}, AppEnv.LOCAL),
        # Empty counts as unset, as in Settings (env_ignore_empty).
        ({"APP_ENV": ""}, AppEnv.LOCAL),
        # Several spellings (possible on Linux): prod in any of them wins, in any order.
        ({"APP_ENV": "dev", "app_env": "prod"}, AppEnv.PROD),
        ({"app_env": "prod", "APP_ENV": "dev"}, AppEnv.PROD),
        ({"APP_ENV": "", "App_Env": "prod"}, AppEnv.PROD),
        ({"APP_ENV": "staging", "app_env": "prod"}, AppEnv.PROD),
        ({"APP_ENV": "local", "app_env": "dev"}, AppEnv.DEV),
    ],
)
def test_app_env_from_environ(environ: dict[str, str], expected: AppEnv) -> None:
    assert app_env_from_environ(environ) is expected


# ===== the value never leaks =====
def test_the_value_appears_in_no_exception_text_and_no_log(
    capsys: pytest.CaptureFixture[str],
) -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    environ = {
        "APP_ENV": "prod",
        "SUPABASE_SECRET_KEY": SB_SECRET,
        "DATABASE_URL": f"postgresql://u:{SB_SECRET}@h/db",
        "LEGACY": f"Bearer {SERVICE_JWT}",
    }

    with structlog.testing.capture_logs() as captured, pytest.raises(StartupRefusedError) as info:
        enforce_no_admin_secrets(environ)

    exc = info.value
    assert exc.variables == ("DATABASE_URL", "LEGACY", "SUPABASE_SECRET_KEY")
    assert "SUPABASE_SECRET_KEY" in str(exc)
    assert "an admin Supabase key is not allowed with APP_ENV=prod" in str(exc)
    # Nothing chained: a decode error's context would carry the value.
    assert exc.__context__ is None
    assert exc.__cause__ is None
    assert [entry["event"] for entry in captured] == ["startup.refused"]
    assert captured[0]["variables"] == ["DATABASE_URL", "LEGACY", "SUPABASE_SECRET_KEY"]
    out, err = capsys.readouterr()
    for secret in (SB_SECRET, SERVICE_JWT, SERVICE_JWT.split(".")[1]):
        assert secret not in str(exc)
        assert secret not in repr(exc)
        assert secret not in repr(exc.args)
        assert secret not in stream.getvalue()
        assert secret not in repr(captured)
        assert secret not in out
        assert secret not in err


def test_the_refusal_is_logged_as_json_with_names_only() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)

    with pytest.raises(StartupRefusedError):
        enforce_no_admin_secrets({"APP_ENV": "prod", "X": SB_SECRET})

    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert [(line["event"], line["variables"], line["level"]) for line in lines] == [
        ("startup.refused", ["X"], "error")
    ]
    assert SB_SECRET not in stream.getvalue()


def test_enforce_is_silent_when_clean_or_not_prod() -> None:
    stream = io.StringIO()
    configure_logging(stream=stream)
    enforce_no_admin_secrets({"APP_ENV": "prod", "X": ANON_JWT})
    enforce_no_admin_secrets({"APP_ENV": "dev", "SUPABASE_SECRET_KEY": SB_SECRET})
    assert stream.getvalue() == ""


# ===== wiring: the API refuses at app creation (Q-PR11-6a) =====
def test_create_app_refuses_an_admin_key_under_prod(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from app.config import Settings
    from app.main import create_app

    monkeypatch.setenv("APP_ENV", "prod")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", SB_SECRET)

    with pytest.raises(StartupRefusedError) as info:
        create_app(Settings(_env_file=None, app_env=AppEnv.LOCAL))

    assert "SUPABASE_SECRET_KEY" in info.value.variables
    out, err = capsys.readouterr()
    assert SB_SECRET not in out + err


def test_create_app_is_unaffected_outside_prod(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import Settings
    from app.main import create_app

    monkeypatch.setenv("SUPABASE_SECRET_KEY", SB_SECRET)  # APP_ENV unset: local
    create_app(Settings(_env_file=None, app_env=AppEnv.LOCAL))


# ===== M1 PR 14 D2a: the API refuses an admin key on dev too; the worker doesn't =====
@pytest.mark.parametrize("app_env", ["dev", "prod"])
@pytest.mark.parametrize(
    "environ",
    [
        {"SUPABASE_SECRET_KEY": ""},
        {"SUPABASE_SECRET_KEY": SB_SECRET},
        {"STORAGE_KEY": SB_SECRET},
        {"LEGACY": f"Bearer {SERVICE_JWT}"},
    ],
    ids=["empty-variable", "secret-key", "marker-elsewhere", "service-jwt"],
)
def test_the_api_set_refuses_on_dev_and_prod(app_env: str, environ: dict[str, str]) -> None:
    with pytest.raises(StartupRefusedError) as info:
        enforce_no_admin_secrets({"APP_ENV": app_env, **environ}, refuse_in=API_REFUSES_IN)
    assert f"not allowed with APP_ENV={app_env}" in str(info.value)
    assert SB_SECRET not in str(info.value)


def test_the_api_set_is_silent_locally_and_the_worker_set_on_dev() -> None:
    local = {"APP_ENV": "local", "SUPABASE_SECRET_KEY": SB_SECRET}
    enforce_no_admin_secrets(local, refuse_in=API_REFUSES_IN)  # the shared local .env
    enforce_no_admin_secrets({"APP_ENV": "dev", "SUPABASE_SECRET_KEY": SB_SECRET})
    enforce_no_admin_secrets(
        {"APP_ENV": "dev", "SUPABASE_SECRET_KEY": SB_SECRET}, refuse_in=WORKER_REFUSES_IN
    )


def test_the_sets_are_what_d2a_says() -> None:
    assert {AppEnv.PROD} == WORKER_REFUSES_IN
    assert {AppEnv.DEV, AppEnv.PROD} == API_REFUSES_IN
