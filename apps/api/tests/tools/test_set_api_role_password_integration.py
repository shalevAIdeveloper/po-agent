"""set_api_role_password against the local stack: the verifier really lets the role log in.

Covers po_api (INTEGRATION_API_DATABASE_URL) and po_worker (INTEGRATION_WORKER_DATABASE_URL,
M1 PR 11). Restores each role's local well-known password afterwards (other integration
tests use it).
"""

import asyncio
from urllib.parse import quote

import asyncpg
import pytest

from tests.integration_support import require_env
from tools import set_api_role_password as tool

pytestmark = pytest.mark.integration

TEMP_PASSWORD = "It-Temp#Pw9!vT2xR7$mL4&pZ8"
ROLE_URL_ENV = {
    "po_api": "INTEGRATION_API_DATABASE_URL",
    "po_worker": "INTEGRATION_WORKER_DATABASE_URL",
}


def _local_verifier(role: tool.Role) -> str:
    return tool.scram_verifier(tool.LOCAL_PASSWORDS[role])


@pytest.mark.parametrize("role", ["po_api", "po_worker"])
async def test_a_scram_verifier_sets_a_working_password(role: tool.Role) -> None:
    admin_url = require_env("INTEGRATION_DATABASE_URL")
    role_url = require_env(ROLE_URL_ENV[role])
    host_part = role_url.rsplit("@", 1)[1]

    try:
        await tool.apply_verifier(admin_url, None, tool.scram_verifier(TEMP_PASSWORD), role)

        conn = await asyncpg.connect(
            f"postgresql://{role}:{quote(TEMP_PASSWORD, safe='')}@{host_part}"
        )
        assert await conn.fetchval("select current_user") == role
        await conn.close()

        with pytest.raises(asyncpg.InvalidPasswordError):
            await asyncpg.connect(role_url)  # the old (local) password no longer works
    finally:
        await tool.apply_verifier(admin_url, None, _local_verifier(role), role)

    conn = await asyncpg.connect(role_url)
    await conn.close()


@pytest.mark.parametrize("role", ["po_api", "po_worker"])
def test_generate_end_to_end_on_the_local_stack(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch, role: tool.Role
) -> None:
    """--generate sets a password that works through the printed connection string."""
    admin_url = require_env("INTEGRATION_DATABASE_URL")
    role_url = require_env(ROLE_URL_ENV[role])
    generated = tool.generate_password()
    monkeypatch.setattr(tool, "generate_password", lambda: generated)

    try:
        assert tool.main(["--generate", "--role", role], prompt=lambda _msg: admin_url) == 0
        out = capsys.readouterr().out
        printed_url = next(
            line.split(": ", 1)[1].strip()
            for line in out.splitlines()
            if f"{role} connection string:" in line
        )

        async def login(url: str) -> str:
            conn = await asyncpg.connect(url)
            try:
                return str(await conn.fetchval("select current_user"))
            finally:
                await conn.close()

        assert asyncio.run(login(printed_url)) == role
    finally:
        asyncio.run(tool.apply_verifier(admin_url, None, _local_verifier(role), role))

    async def still_local() -> None:
        conn = await asyncpg.connect(role_url)
        await conn.close()

    asyncio.run(still_local())
