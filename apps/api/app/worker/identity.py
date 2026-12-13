"""Who the worker is: its id for claim_job, and the DB user it runs as (ADR 0013, D3, D5).

With EXTRACTION_ENABLED=true the worker refuses to start unless it is po_worker, checked
twice (plan Q-PR12-5): the DATABASE_URL user before connecting, so a leftover po_api URL is
refused without logging in, and `session_user` / `current_user` after. Neither the user
name nor the URL is ever logged.
"""

import os
import re
import secrets
import socket
from typing import Final
from urllib.parse import unquote, urlsplit

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

WORKER_ROLE: Final = "po_worker"
# Supavisor adds the project ref: `po_worker.<ref>`.
_URL_USER: Final = re.compile(r"po_worker(\.[a-z0-9]{1,64})?")
_ID_MAX: Final = 64
_IDENTITY = text("select session_user::text, current_user::text")


def worker_id(
    hostname: str | None = None, pid: int | None = None, suffix: str | None = None
) -> str:
    """`<host>-<pid>-<8 hex>`, within claim_job's `^[a-z0-9-]{1,64}$`; one per process."""
    host = socket.gethostname() if hostname is None else hostname
    pid = os.getpid() if pid is None else pid
    suffix = secrets.token_hex(4) if suffix is None else suffix
    host = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", host.lower())).strip("-")
    tail = f"-{pid}-{suffix}"
    host = host[: _ID_MAX - len(tail)].rstrip("-") or "w"
    return host + tail


def url_user_is_worker(url: str | None) -> bool:
    if not url:
        return False
    try:
        user = urlsplit(url).username
    except ValueError:
        return False
    return user is not None and _URL_USER.fullmatch(unquote(user)) is not None


async def db_user_is_worker(engine: AsyncEngine) -> bool:
    async with engine.connect() as conn:
        row = (await conn.execute(_IDENTITY)).one()
    return (row[0], row[1]) == (WORKER_ROLE, WORKER_ROLE)
