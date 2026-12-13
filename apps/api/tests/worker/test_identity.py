"""The worker id for claim_job and the po_worker identity check (PR 12 plan D3, Q-PR12-5)."""

import re

import pytest

from app.worker.identity import url_user_is_worker, worker_id

CLAIM_JOB_ID = re.compile(r"[a-z0-9-]{1,64}")


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("worker-7f9c", "worker-7f9c-42-0a1b2c3d"),
        ("Railway_Host.internal", "railway-host-internal-42-0a1b2c3d"),
        ("--a..b--", "a-b-42-0a1b2c3d"),
        ("", "w-42-0a1b2c3d"),
        ("___", "w-42-0a1b2c3d"),
    ],
)
def test_the_host_is_sanitised(host: str, expected: str) -> None:
    assert worker_id(host, 42, "0a1b2c3d") == expected


def test_a_long_host_is_cut_to_64_characters() -> None:
    wid = worker_id("h" * 70 + "-x", 4194304, "0a1b2c3d")

    assert len(wid) == 64
    assert wid.endswith("-4194304-0a1b2c3d")
    assert CLAIM_JOB_ID.fullmatch(wid)


def test_the_default_id_fits_claim_job_and_is_unique_per_call() -> None:
    first, second = worker_id(), worker_id()

    assert CLAIM_JOB_ID.fullmatch(first)
    assert first != second


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://po_worker:pw@127.0.0.1:54322/postgres",
        "postgresql://po_worker.abcdefghijklmnop:pw@aws-0.pooler.supabase.com:6543/postgres",
        "postgres://po_worker@db.example.com/postgres",
    ],
)
def test_po_worker_urls_pass(url: str) -> None:
    assert url_user_is_worker(url)


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        "postgresql://po_api:pw@127.0.0.1:54322/postgres",
        "postgresql://po_api.ref:pw@pooler/postgres",
        "postgresql://postgres:pw@127.0.0.1:54322/postgres",
        "postgresql://po_worker_admin:pw@host/postgres",
        "postgresql://PO_WORKER:pw@host/postgres",
        "postgresql://po_worker.:pw@host/postgres",
        "postgresql://127.0.0.1:54322/postgres",
        "postgresql://po_worker:pw@[::1/postgres",
    ],
)
def test_other_urls_fail(url: str | None) -> None:
    assert not url_user_is_worker(url)
