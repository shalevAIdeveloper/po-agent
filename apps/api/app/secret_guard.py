"""P4 startup scan: no admin Supabase key under APP_ENV=prod (ADR 0013, plan D5, Q-PR11-6).

The Supabase secret key bypasses storage RLS for every org and is the `service_role` key.
It may sit on the dev worker only, until pilot gate P4 closes. Under APP_ENV=prod, the
worker and the API refuse to start when the environment has:
  - a SUPABASE_SECRET_KEY variable (even empty);
  - a variable named JWT_SECRET or ..._JWT_SECRET (even empty): the legacy signing secret
    can mint a service_role token, and its value has no shape to match;
  - `sb_secret_` anywhere in any value (a key inside a URL or a `Bearer` value counts);
  - a JWT anywhere in any value whose payload `role` is service_role or supabase_admin
    (legacy keys). The payload is only decoded, never verified; what doesn't parse is
    ignored.

The API refuses under APP_ENV=dev too (M1 PR 14 plan D2a, owner 2026-12-15): only the
worker holds the secret key, on dev only, and the API never reaches the `parses` bucket.

Every value in the environment is scanned, not only Settings fields (`extra="ignore"`).
Runs before Settings and before logging is configured with anything. The error and the
log line name the variables, never a value; nothing is chained to the exception.
"""

import base64
import binascii
import itertools
import json
import re
from collections.abc import Mapping
from typing import Final

import structlog

from app.config import AppEnv
from app.logging import configure_logging

log = structlog.get_logger(__name__)

# A variable name and a key prefix, not secrets.
SECRET_KEY_VARIABLE = "SUPABASE_SECRET_KEY"  # noqa: S105
SECRET_KEY_MARKER = "sb_secret_"  # noqa: S105
JWT_SECRET_NAME = re.compile(r"(^|_)JWT_SECRET$", re.IGNORECASE)
ADMIN_ROLES = frozenset({"service_role", "supabase_admin"})
# A Supabase key's payload is a few hundred characters; anything far larger isn't one.
MAX_JWT_PAYLOAD_CHARS = 16_384

# Where each process refuses an admin key: the worker on prod only (P4: it holds the secret
# key on dev), the API everywhere but local (D2a).
WORKER_REFUSES_IN: Final = frozenset({AppEnv.PROD})
API_REFUSES_IN: Final = frozenset({AppEnv.DEV, AppEnv.PROD})

# JWT parts are base64url; anything else (space, `?`, `&`, `=`, `:`, `/`, quotes) separates.
_NOT_TOKEN = re.compile(r"[^A-Za-z0-9_\-.]+")


class StartupRefusedError(RuntimeError):
    """Startup refused; carries variable names only, never a value."""

    def __init__(self, variables: tuple[str, ...], app_env: AppEnv = AppEnv.PROD) -> None:
        self.variables = variables
        super().__init__(
            f"{', '.join(variables)}: an admin Supabase key is not allowed"
            f" with APP_ENV={app_env.value}"
        )


def app_env_from_environ(environ: Mapping[str, str]) -> AppEnv:
    """The strictest APP_ENV among all spellings of the name; unset, empty or unknown: LOCAL.

    Settings matches names case-insensitively, and on Linux `APP_ENV` and `app_env` can both
    exist: whichever Settings picks, `prod` in any of them turns the scan on. Empty counts as
    unset, as in Settings; an unknown value makes Settings refuse to start right after.
    """
    values = {value.strip().lower() for name, value in environ.items() if name.upper() == "APP_ENV"}
    for app_env in (AppEnv.PROD, AppEnv.DEV):
        if app_env.value in values:
            return app_env
    return AppEnv.LOCAL


def _payload_role(payload: str) -> object:
    """The decoded payload's `role`, or None for anything that isn't a JSON object."""
    try:
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        claims = json.loads(decoded)
    except (binascii.Error, ValueError, RecursionError):
        return None
    return claims.get("role") if isinstance(claims, dict) else None


def _has_admin_jwt(value: str) -> bool:
    for chunk in _NOT_TOKEN.split(value):
        if chunk.count(".") < 2:
            continue
        parts = chunk.split(".")
        # Every run of three dot-separated parts is a candidate (a JWT after "a.b." too).
        for header, payload in itertools.pairwise(parts[:-1]):
            # A JSON object's base64 always starts with "e" ('{' is 0x7B).
            if not header or not payload.startswith("e") or len(payload) > MAX_JWT_PAYLOAD_CHARS:
                continue
            role = _payload_role(payload)
            if isinstance(role, str) and role in ADMIN_ROLES:
                return True
    return False


def _is_admin_secret(name: str, value: str) -> bool:
    if name.upper() == SECRET_KEY_VARIABLE or JWT_SECRET_NAME.search(name):
        return True
    if SECRET_KEY_MARKER in value.lower():
        return True
    return _has_admin_jwt(value)


def refuse_admin_secrets(
    environ: Mapping[str, str],
    app_env: AppEnv,
    *,
    refuse_in: frozenset[AppEnv] = WORKER_REFUSES_IN,
) -> None:
    """Raises StartupRefusedError in `refuse_in` if any variable carries an admin key."""
    if app_env not in refuse_in:
        return
    offending = tuple(
        sorted(name for name, value in environ.items() if _is_admin_secret(name, value))
    )
    if offending:
        raise StartupRefusedError(offending, app_env)


def enforce_no_admin_secrets(
    environ: Mapping[str, str], *, refuse_in: frozenset[AppEnv] = WORKER_REFUSES_IN
) -> None:
    """The startup call: scan, and on a refusal log `startup.refused` (names only), re-raise.

    Logging is configured here (defaults) only if nothing configured it yet, so the line
    goes out as JSON even though Settings never loaded.
    """
    try:
        refuse_admin_secrets(environ, app_env_from_environ(environ), refuse_in=refuse_in)
    except StartupRefusedError as refused:
        if not structlog.is_configured():
            configure_logging()
        log.error("startup.refused", variables=list(refused.variables))
        raise
