"""Set a role's password on a hosted project without sending it in plain text (A2, 0.5b).

The role is po_api (default) or po_worker (`--role po_worker`, M1 PR 11); nothing else is
accepted. Runs on the operator's machine only; never deployed. It asks (hidden input) for:
  1. the `postgres` session-pooler connection string of the project (Dashboard → Connect);
  2. the role's new password, twice — or, with --generate, creates one itself (40 letters
     and digits) and prints it once at the end, together with the role's connection string.
After each hidden input it prints only what arrived (length, expected prefix), never content.
It computes the SCRAM-SHA-256 verifier locally and runs
`ALTER ROLE <role> PASSWORD '<verifier>'`, so neither the SQL editor's saved snippets
nor database logs ever see the password itself (sec M2, 0.5b). Postgres stores a
pre-hashed SCRAM verifier as is.

Usage (from apps/api, PowerShell):
    uv run python -m tools.set_api_role_password --generate [--role po_worker] [--ca-file <ca.crt>]
Then check: uv run python -m tools.check_api_role [--role po_worker]
Runbook: docs/runbooks/supabase-project.md
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import hashlib
import hmac
import re
import secrets
import ssl
import string
import sys
from collections.abc import Callable
from urllib.parse import parse_qs, quote, unquote, urlsplit, urlunsplit

import asyncpg

from tools.check_api_role import (
    LOCAL_HOSTS,
    LOCAL_PASSWORDS,
    ROLES,
    WEAK_SSLMODES,
    Role,
    ToolError,
    check_role,
    tls_context,
)

SCRAM_ITERATIONS = 4096  # Postgres' default (scram_iterations)
MIN_LENGTH = 24
MAX_LENGTH = 72
VERIFIER = re.compile(r"^SCRAM-SHA-256\$\d+:[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+:[A-Za-z0-9+/=]+$")
CONNECT_TIMEOUT_SECONDS = 15.0


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def scram_verifier(
    password: str, salt: bytes | None = None, iterations: int = SCRAM_ITERATIONS
) -> str:
    """The SCRAM-SHA-256 verifier Postgres stores (RFC 5802 / RFC 7677).

    Only printable ASCII passwords are accepted (see validate_password), for which
    SASLprep is the identity, so this matches what the server would compute.
    """
    salt = salt if salt is not None else secrets.token_bytes(16)
    salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    return f"SCRAM-SHA-256${iterations}:{_b64(salt)}${_b64(stored_key)}:{_b64(server_key)}"


def validate_password(password: str, confirm: str) -> None:
    if password != confirm:
        raise ToolError("The two passwords don't match.")
    if not MIN_LENGTH <= len(password) <= MAX_LENGTH:
        raise ToolError(f"Use a generated password of {MIN_LENGTH}-{MAX_LENGTH} characters.")
    # Printable ASCII only (no spaces): SASLprep is then a no-op, and the password is
    # safe in a connection string once percent-encoded.
    if not all(33 <= ord(ch) <= 126 for ch in password):
        raise ToolError(
            "Use printable ASCII characters only (letters, digits, symbols; no spaces)."
        )
    if password in LOCAL_PASSWORDS.values():
        raise ToolError("That is a public local password; generate a new one.")


def parse_admin_url(url: str, ca_file: str | None) -> tuple[str, ssl.SSLContext | None]:
    url = url.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("postgres", "postgresql") or not parts.hostname:
        raise ToolError("Expected a postgresql:// connection string.")
    if unquote(parts.username or "").split(".", 1)[0] != "postgres":
        raise ToolError("Use the project's `postgres` connection string (session pooler).")
    if not parts.password:
        raise ToolError("The connection string has no password.")
    sslmode = (parse_qs(parts.query).get("sslmode") or [""])[0].lower()
    if sslmode in WEAK_SSLMODES:
        raise ToolError(f"sslmode={sslmode} would allow an unencrypted connection; remove it.")
    context = None if parts.hostname in LOCAL_HOSTS else tls_context(ca_file)
    return url, context


# One fixed statement per role: the role name is never formatted from input.
_ALTER_ROLE: dict[Role, str] = {
    "po_api": "alter role po_api password '{verifier}'",
    "po_worker": "alter role po_worker password '{verifier}'",
}


async def apply_verifier(
    admin_url: str, ssl_context: ssl.SSLContext | None, verifier: str, role: str = "po_api"
) -> None:
    checked = check_role(role)
    if not VERIFIER.fullmatch(verifier):
        raise ToolError("Internal error: unexpected verifier format.")
    try:
        conn = await asyncpg.connect(
            admin_url,
            timeout=CONNECT_TIMEOUT_SECONDS,
            statement_cache_size=0,
            ssl=ssl_context if ssl_context is not None else False,
        )
    except Exception as error:  # reported by type only, never with details
        raise ToolError(f"Could not connect ({type(error).__name__}).") from None
    try:
        exists = await conn.fetchval("select 1 from pg_roles where rolname = $1", checked)
        if not exists:
            raise ToolError(f"Role {checked} doesn't exist yet: apply the migrations first.")
        # ALTER ROLE takes no bind parameters; the verifier is checked against VERIFIER
        # above (base64, digits and `$:` only), so it can't break out of the literal.
        await conn.execute(_ALTER_ROLE[checked].format(verifier=verifier))
    except asyncpg.PostgresError as error:
        raise ToolError(f"ALTER ROLE failed ({type(error).__name__}).") from None
    finally:
        await conn.close()


GENERATED_LENGTH = 40
GENERATED_ALPHABET = string.ascii_letters + string.digits


def generate_password(length: int = GENERATED_LENGTH) -> str:
    """Letters and digits only: nothing to percent-encode in a connection string."""
    return "".join(secrets.choice(GENERATED_ALPHABET) for _ in range(length))


def describe_url_input(value: str) -> str:
    """What was received, without any of its content (hidden prompts are easy to mis-paste)."""
    starts = "yes" if value.startswith(("postgresql://", "postgres://")) else "no"
    return f"received {len(value)} chars, starts with postgresql://: {starts}"


def describe_secret_input(value: str) -> str:
    return f"received {len(value)} chars"


def api_role_url(admin_url: str, password: str, role: str = "po_api") -> str:
    """The role's connection string on the same pooler: user postgres.<ref> → <role>.<ref>."""
    checked = check_role(role)
    parts = urlsplit(admin_url)
    user = unquote(parts.username or "")
    suffix = user.split(".", 1)[1] if "." in user else ""
    role_user = f"{checked}.{suffix}" if suffix else checked
    hostport = parts.netloc.rsplit("@", 1)[1]
    netloc = f"{role_user}:{quote(password, safe='')}@{hostport}"
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))


def main(argv: list[str] | None = None, prompt: Callable[[str], str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.set_api_role_password")
    parser.add_argument("--ca-file", help="Supabase CA certificate for verify-full TLS")
    parser.add_argument(
        "--generate",
        action="store_true",
        help=f"generate a {GENERATED_LENGTH}-character password and print it once at the end",
    )
    parser.add_argument(
        "--role", choices=ROLES, default="po_api", help="the role to set (default: po_api)"
    )
    args = parser.parse_args(argv)
    role: Role = check_role(args.role)
    ask = prompt if prompt is not None else (getpass.getpass if sys.stdin.isatty() else None)
    try:
        if ask is None:
            raise ToolError("Run this in an interactive terminal: it asks for the secrets.")
        # Paste into a hidden prompt can pick up stray whitespace or line breaks: strip
        # them (passwords may not contain spaces anyway) and confirm what arrived.
        raw_url = ask("postgres connection string (input hidden): ").strip()
        print(describe_url_input(raw_url))
        admin_url, context = parse_admin_url(raw_url, args.ca_file)

        if args.generate:
            password = generate_password()
        else:
            password = ask(f"new {role} password (input hidden): ").strip()
            print(describe_secret_input(password))
            confirm = ask(f"repeat the {role} password: ").strip()
            print(describe_secret_input(confirm))
        validate_password(password, password if args.generate else confirm)
        asyncio.run(apply_verifier(admin_url, context, scram_verifier(password), role))
    except ToolError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1

    print(f"{role} password set (only a SCRAM verifier was sent).")
    if args.generate:
        # Shown once, at the very end, so it's the last thing on screen to copy.
        label = f"{role} connection string:"
        print()
        print("Save these in your password manager NOW; they are not stored anywhere else:")
        print(f"  {role + ' password:':<{len(label)}} {password}")
        print(f"  {label} {api_role_url(admin_url, password, role)}")
        print()
        print("Then clear the screen and scrollback: cls (PowerShell: Clear-Host).")
    role_arg = "" if role == "po_api" else f" --role {role}"
    print(f"Next: uv run python -m tools.check_api_role{role_arg} --ca-file <certificate>")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
