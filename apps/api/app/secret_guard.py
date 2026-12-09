"""P4 startup scan: no admin Supabase key under APP_ENV=prod (ADR 0013, plan D5, Q-PR11-6).

The Supabase secret key bypasses storage RLS for every org and is the `service_role` key.
It may sit on the dev worker only, until pilot gate P4 closes. Under APP_ENV=prod, the
worker and the API refuse to start when the environment has:
  - a SUPABASE_SECRET_KEY variable (even empty);
  - `sb_secret_` anywhere in any value (a key inside a URL or a `Bearer` value counts);
  - a JWT anywhere in any value whose payload `role` is service_role or supabase_admin
    (legacy keys). The payload is only decoded, never verified; what doesn't parse is
    ignored.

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

import structlog

from app.config import AppEnv
from app.logging import configure_logging

log = structlog.get_logger(__name__)

# A variable name and a key prefix, not secrets.
SECRET_KEY_VARIABLE = "SUPABASE_SECRET_KEY"  # noqa: S105
SECRET_KEY_MARKER = "sb_secret_"  # noqa: S105
ADMIN_ROLES = frozenset({"service_role", "supabase_admin"})
# A Supabase key's payload is a few hundred characters; anything far larger isn't one.
MAX_JWT_PAYLOAD_CHARS = 16_384

# JWT parts are base64url; anything else (space, `?`, `&`, `=`, `:`, `/`, quotes) separates.
_NOT_TOKEN = re.compile(r"[^A-Za-z0-9_\-.]+")


class StartupRefusedError(RuntimeError):
    """Startup refused; carries variable names only, never a value."""

    def __init__(self, variables: tuple[str, ...]) -> None:
        self.variables = variables
        super().__init__(
            f"{', '.join(variables)}: an admin Supabase key is not allowed with APP_ENV=prod"
        )


def app_env_from_environ(environ: Mapping[str, str]) -> AppEnv:
    """APP_ENV as Settings will read it (name case-insensitive); unknown values: LOCAL.

    An unknown value makes Settings refuse to start anyway, right after this scan.
    """
    for name, value in environ.items():
        if name.upper() == "APP_ENV":
            try:
                return AppEnv(value.strip().lower())
            except ValueError:
                return AppEnv.LOCAL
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
    if name.upper() == SECRET_KEY_VARIABLE:
        return True
    if SECRET_KEY_MARKER in value.lower():
        return True
    return _has_admin_jwt(value)


def refuse_admin_secrets(environ: Mapping[str, str], app_env: AppEnv) -> None:
    """Raises StartupRefusedError under PROD if any variable carries an admin key; else no-op."""
    if app_env is not AppEnv.PROD:
        return
    offending = tuple(
        sorted(name for name, value in environ.items() if _is_admin_secret(name, value))
    )
    if offending:
        raise StartupRefusedError(offending)


def enforce_no_admin_secrets(environ: Mapping[str, str]) -> None:
    """The startup call: scan, and on a refusal log `startup.refused` (names only), re-raise.

    Logging is configured here (defaults) only if nothing configured it yet, so the line
    goes out as JSON even though Settings never loaded.
    """
    try:
        refuse_admin_secrets(environ, app_env_from_environ(environ))
    except StartupRefusedError as refused:
        if not structlog.is_configured():
            configure_logging()
        log.error("startup.refused", variables=list(refused.variables))
        raise
