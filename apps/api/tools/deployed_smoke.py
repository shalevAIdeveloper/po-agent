"""Deployed smoke for M1's acceptance criterion 1 (M1 PR 16a T7; run by the owner in 16b).

Signs in as a member (hidden password prompt), uploads one committed synthetic fixture
per input type (PDF, PNG, JPG, XLSX, CSV, EML) to the deployed API **one at a time**, and
passes when each reaches `extracted` with a `po_extraction.v1` extraction that validates,
or `failed` with a known error code, within 120 s of its upload's answer. The worker runs
one job at a time (ADR 0013), so a parallel upload would fail the 2-minute rule for the
wrong reason.

Owner only: never run by agents or CI (agent deny rule). The deployed worker makes live
model calls (about 6-8, estimate under $0.50; the org's daily cap is $5). Use a fresh org
for each run: an already uploaded file comes back as a duplicate and can't be timed.

Prints per file: type, case, document id, final status, error code, seconds, schema
validity. Never the token, the password, the email, a filename from the API or any
extracted value.

Usage (from apps/api, PowerShell):
    uv run python -m tools.deployed_smoke --api-url https://<api-domain> `
        --supabase-url https://ynscpsuhflxyklsfhdei.supabase.co `
        --publishable-key sb_publishable_... --email you@example.com --org <org uuid> `
        --confirm-host <api-domain> --confirm-host ynscpsuhflxyklsfhdei.supabase.co
Runbook: docs/runbooks/railway.md §8.2.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import ValidationError

from app.extraction.inputs.detect import detect_kind
from app.extraction.inputs.limits import UPLOAD_MIME_BY_KIND
from app.extraction.schema import PurchaseOrderExtraction
from app.messages import MESSAGES as KNOWN_ERROR_CODES
from tools._operator import (
    ToolError,
    check_origin,
    check_publishable_key,
    client,
    describe_secret_input,
    hidden_prompt,
    json_body,
    sign_in,
)

FIXTURES_DIR: Final = Path(__file__).resolve().parents[1] / "evals" / "fixtures"
# One committed synthetic case per input type (Q-PR16a-7): (kind, case, source file).
CASES: Final = (
    ("pdf", "pdf_grid_basic", "source.pdf"),
    ("png", "scan_png_screenshot", "source.png"),
    ("jpeg", "scan_jpg_phone_photo", "source.jpg"),
    ("xlsx", "xlsx_extra_columns", "source.xlsx"),
    ("csv", "csv_comma_quoted_fields", "source.csv"),
    ("eml", "eml_plain_inline_table", "source.eml"),
)
DEADLINE_SECONDS: Final = 120.0  # m1.md acceptance criterion 1
POLL_SECONDS: Final = 3.0
SCHEMA_VERSION: Final = "po_extraction.v1"
FINAL_STATUSES: Final = frozenset({"extracted", "failed"})
SPEND_LIMIT_REACHED: Final = "spend_limit_reached"
_CODE: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class Fixture:
    kind: str
    case: str
    filename: str
    data: bytes

    @property
    def mime(self) -> str:
        return UPLOAD_MIME_BY_KIND[self.kind]


@dataclass(frozen=True, slots=True)
class Outcome:
    kind: str
    case: str
    document_id: str
    status: str
    error_code: str | None
    seconds: float | None
    schema: str  # valid | invalid | -
    verdict: str  # PASS | WARN | FAIL
    note: str = ""

    def line(self) -> str:
        seconds = "not timed" if self.seconds is None else f"{self.seconds:.0f}s"
        text = (
            f"{self.verdict:<4} {self.kind:<5} {self.case:<26} {self.document_id:<36} "
            f"{self.status:<10} {self.error_code or '-':<24} {seconds:>9} schema: {self.schema}"
        )
        return f"{text}  {self.note}" if self.note else text


def load_fixtures(root: Path = FIXTURES_DIR) -> list[Fixture]:
    """Reads the six sources; each must exist, be synthetic and detect as its type."""
    fixtures: list[Fixture] = []
    for kind, case, filename in CASES:
        folder = root / case
        try:
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
            data = (folder / filename).read_bytes()
        except (OSError, ValueError):
            raise ToolError(f"Fixture {case} is missing or unreadable.") from None
        if meta.get("synthetic") is not True:
            raise ToolError(f"Fixture {case} is not marked synthetic.")
        try:
            detected = detect_kind(data)
        except Exception:
            raise ToolError(f"Fixture {case} is not a valid {kind} file.") from None
        if detected != kind:
            raise ToolError(f"Fixture {case} detects as {detected}, expected {kind}.")
        fixtures.append(Fixture(kind, case, filename, data))
    return fixtures


def _code(value: object) -> str | None:
    """A stable code from the API, or None: anything else is never printed."""
    return value if isinstance(value, str) and _CODE.fullmatch(value) else None


class Smoke:
    def __init__(
        self,
        api: httpx.Client,
        token: str,
        org_id: UUID,
        *,
        allow_duplicates: bool = False,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api = api
        self._headers = {"Authorization": f"Bearer {token}", "X-Org-Id": str(org_id)}
        self._allow_duplicates = allow_duplicates
        self._clock = clock
        self._sleep = sleep

    def _get(self, path: str) -> httpx.Response:
        try:
            return self._api.get(path, headers=self._headers)
        except httpx.HTTPError as error:
            raise ToolError(f"Request failed ({type(error).__name__}).") from None

    def run_one(self, fixture: Fixture) -> Outcome:
        def outcome(
            document_id: str,
            status: str,
            *,
            error_code: str | None,
            seconds: float | None,
            schema: str,
            verdict: str,
            note: str = "",
        ) -> Outcome:
            return Outcome(
                fixture.kind,
                fixture.case,
                document_id,
                status,
                error_code,
                seconds,
                schema,
                verdict,
                note,
            )

        try:
            response = self._api.post(
                "/documents",
                headers=self._headers,
                files={"file": (fixture.filename, fixture.data, fixture.mime)},
            )
        except httpx.HTTPError as error:
            return outcome(
                "-",
                "upload",
                error_code=None,
                seconds=None,
                schema="-",
                verdict="FAIL",
                note=f"upload failed ({type(error).__name__})",
            )
        started = self._clock()
        body = json_body(response)
        if response.status_code not in (200, 201):
            code = _code(body.get("detail"))
            return outcome(
                "-",
                "upload",
                error_code=code,
                seconds=None,
                schema="-",
                verdict="FAIL",
                note=f"upload HTTP {response.status_code}",
            )
        try:
            document_id = str(UUID(str(body.get("id"))))
        except ValueError:
            return outcome(
                "-",
                "upload",
                error_code=None,
                seconds=None,
                schema="-",
                verdict="FAIL",
                note="upload answered without a document id",
            )
        duplicate = response.status_code == 200 or body.get("duplicate") is True
        if duplicate and not self._allow_duplicates:
            return outcome(
                document_id,
                _code(body.get("status")) or "-",
                error_code=None,
                seconds=None,
                schema="-",
                verdict="FAIL",
                note="duplicate: this org already has the file; use a fresh org",
            )
        status, error_code = self._wait(document_id, started)
        seconds = None if duplicate else self._clock() - started
        if status not in FINAL_STATUSES:
            note = f"not final within {DEADLINE_SECONDS:.0f}s"
            extraction = json_body(self._get(f"/documents/{document_id}/extraction"))
            if _code(extraction.get("error_code")) == SPEND_LIMIT_REACHED:
                note += " (spend_limit_reached: the org's daily cap)"
            return outcome(
                document_id,
                status,
                error_code=error_code,
                seconds=seconds,
                schema="-",
                verdict="FAIL",
                note=note,
            )
        if status == "failed":
            if error_code in KNOWN_ERROR_CODES:
                return outcome(
                    document_id,
                    status,
                    error_code=error_code,
                    seconds=seconds,
                    schema="-",
                    verdict="WARN",
                    note="failed with a known code: look at it (a synthetic case shouldn't fail)",
                )
            return outcome(
                document_id,
                status,
                error_code=error_code,
                seconds=seconds,
                schema="-",
                verdict="FAIL",
                note="failed with an unknown code",
            )
        schema = self._schema(document_id)
        return outcome(
            document_id,
            status,
            error_code=None,
            seconds=seconds,
            schema=schema,
            verdict="PASS" if schema == "valid" else "FAIL",
        )

    def _wait(self, document_id: str, started: float) -> tuple[str, str | None]:
        status, error_code = "-", None
        while True:
            response = self._get(f"/documents/{document_id}")
            if response.status_code == 200:
                body = json_body(response)
                status = _code(body.get("status")) or "-"
                error_code = _code(body.get("error_code"))
                if status in FINAL_STATUSES:
                    return status, error_code
            else:
                status = f"HTTP {response.status_code}"
            if self._clock() - started >= DEADLINE_SECONDS:
                return status, error_code
            self._sleep(POLL_SECONDS)

    def _schema(self, document_id: str) -> str:
        response = self._get(f"/documents/{document_id}/extraction")
        if response.status_code != 200:
            return "invalid"
        body = json_body(response)
        if body.get("status") != "succeeded" or body.get("schema_version") != SCHEMA_VERSION:
            return "invalid"
        try:
            PurchaseOrderExtraction.model_validate_json(json.dumps(body.get("parsed")))
        except ValidationError:
            return "invalid"
        return "valid"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.deployed_smoke",
        description="M1 acceptance criterion 1 against the deployed API (owner only).",
        allow_abbrev=False,
    )
    parser.add_argument("--api-url", required=True)
    parser.add_argument("--supabase-url", required=True)
    parser.add_argument("--publishable-key", required=True, help="sb_publishable_... (public)")
    parser.add_argument("--email", required=True, help="the member's email (never printed)")
    parser.add_argument("--org", required=True, help="a fresh org's id (UUID)")
    parser.add_argument(
        "--confirm-host", action="append", default=[], help="each non-local host, once"
    )
    parser.add_argument("--allow-duplicates", action="store_true")
    return parser


def _confirmed(url: str, hosts: Collection[str], name: str) -> str:
    host = (urlsplit(url.strip()).hostname or "").lower()
    return check_origin(url, host if host in hosts else None, name)


def main(
    argv: list[str] | None = None,
    prompt_secret: Callable[[str], str] | None = None,
    ask: Callable[[str], str] | None = None,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    args = _parser().parse_args(argv)
    if prompt_secret is None:
        prompt_secret = hidden_prompt()
    if ask is None and sys.stdin.isatty():
        ask = input
    try:
        confirmed = {host.strip().lower() for host in args.confirm_host}
        api_url = _confirmed(args.api_url, confirmed, "--api-url")
        supabase_url = _confirmed(args.supabase_url, confirmed, "--supabase-url")
        key = check_publishable_key(args.publishable_key)
        try:
            org_id = UUID(args.org)
        except ValueError:
            raise ToolError("--org must be an organization id (UUID).") from None
        fixtures = load_fixtures()
        if prompt_secret is None or ask is None:
            raise ToolError("Run this interactively: it asks for the password.")
        password = prompt_secret("Password of that member (input hidden): ")
        print(describe_secret_input(password))
        with client(supabase_url, transport) as auth:
            token = sign_in(auth, key, args.email.strip(), password)
        del password
        print(f"Signed in. API: {urlsplit(api_url).hostname}, org: {org_id}")
        print(
            f"Uploads {len(fixtures)} synthetic files one at a time: "
            + ", ".join(f.case for f in fixtures)
        )
        print(
            "The deployed worker makes live model calls (about 6-8, estimate under $0.50; "
            "the org's daily cap is $5)."
        )
        if ask("Start? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Not started.")
            return 0
        outcomes: list[Outcome] = []
        with client(api_url, transport) as api:
            smoke = Smoke(
                api, token, org_id, allow_duplicates=args.allow_duplicates, clock=clock, sleep=sleep
            )
            for fixture in fixtures:
                result = smoke.run_one(fixture)
                outcomes.append(result)
                print(result.line(), flush=True)
    except ToolError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    except Exception as error:  # fixed text only (`sec` PR 16a L5): never the details
        print(f"error: unexpected failure ({type(error).__name__}).", file=sys.stderr)
        return 1
    failed = [o for o in outcomes if o.verdict == "FAIL"]
    warned = [o for o in outcomes if o.verdict == "WARN"]
    print(
        f"Result: {len(outcomes) - len(failed)}/{len(outcomes)} passed"
        + (f", {len(warned)} with a WARN" if warned else "")
        + ("" if not failed else f", {len(failed)} FAILED")
    )
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
