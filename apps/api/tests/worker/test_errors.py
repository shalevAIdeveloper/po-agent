"""Every outcome code has exactly one class (ADR 0013 "Error classes", Q-PR12-10)."""

import re
from pathlib import Path
from typing import get_args

import pytest

from app.extraction.inputs.errors import InputErrorCode
from app.extraction.structured_call import FailureCode
from app.llm.errors import TRANSIENT_CODES, LLMErrorCode
from app.worker.errors import (
    CLASSES,
    CODE_PATTERN,
    NOT_WORKER_CODES,
    ErrorClass,
    JobError,
    UnknownErrorCodeError,
    classify,
)

MIGRATIONS = Path(__file__).resolve().parents[4] / "supabase" / "migrations"

# ADR 0013's table, less lease_expired: only claim_job writes it (`sec` PR 12 M-1).
ADR_0013 = {
    "llm_rate_limited": ErrorClass.TRANSIENT,
    "llm_unavailable": ErrorClass.TRANSIENT,
    "db_unavailable": ErrorClass.TRANSIENT,
    "storage_unavailable": ErrorClass.TRANSIENT,
    "llm_timeout": ErrorClass.FINAL,
    "llm_refusal": ErrorClass.FINAL,
    "llm_truncated": ErrorClass.FINAL,
    "schema_validation_failed": ErrorClass.FINAL,
    "llm_bad_request": ErrorClass.FINAL,
    "llm_provider_error": ErrorClass.FINAL,
    "source_mismatch": ErrorClass.FINAL,
    "source_missing": ErrorClass.FINAL,
    "internal_error": ErrorClass.FINAL,
    "llm_auth": ErrorClass.CONFIGURATION,
    "llm_config": ErrorClass.CONFIGURATION,
    # Q-PR14-13 (owner, 2026-12-15): the worker's storage key refused.
    "storage_auth": ErrorClass.CONFIGURATION,
    "spend_limit_reached": ErrorClass.DEFERRED,
}


@pytest.mark.parametrize(("code", "expected"), sorted(ADR_0013.items()))
def test_adr_0013_table(code: str, expected: ErrorClass) -> None:
    assert classify(code) is expected


def test_every_llm_code_is_classified_and_the_transient_ones_are_transient() -> None:
    for code in get_args(LLMErrorCode):
        assert code in CLASSES
    assert {c for c in TRANSIENT_CODES if classify(c) is ErrorClass.TRANSIENT} == TRANSIENT_CODES
    assert classify("llm_replay_miss") is ErrorClass.FINAL


def test_every_parse_and_call_failure_code_is_final() -> None:
    for code in (*get_args(InputErrorCode), *get_args(FailureCode)):
        assert classify(code) is ErrorClass.FINAL, code


def test_the_requeue_cap_is_final() -> None:
    assert classify("requeue_limit_reached") is ErrorClass.FINAL


def test_codes_the_status_guards_refuse_from_po_worker_have_no_class() -> None:
    # `sec` PR 12 M-1: a final write with one would be 42501, the job would stay running and
    # be re-run (and billed) after its lease. The guards' own list, read from the migration.
    sql = (MIGRATIONS / "20261208120404_documents_jobs_extractions.sql").read_text(encoding="utf-8")
    refused = set(re.findall(r"new\.(?:error_code|last_error) in \(([^)]*)\)", sql))
    codes = {code.strip(" '") for group in refused for code in group.split(",")}

    assert codes == NOT_WORKER_CODES == {"lease_expired", "upload_mismatch"}
    assert not NOT_WORKER_CODES & set(CLASSES)


def test_every_code_fits_the_columns_format() -> None:
    for code in CLASSES:
        assert CODE_PATTERN.fullmatch(code), code


def test_an_unknown_code_is_an_error_without_echoing_it() -> None:
    with pytest.raises(UnknownErrorCodeError) as error:
        classify("canary_code")

    assert "canary" not in str(error.value)


def test_a_job_error_is_its_code_only() -> None:
    assert str(JobError("source_missing")) == "source_missing"


@pytest.mark.parametrize("code", ["", "Has Upper", "with text: ACME", "x" * 65])
def test_a_job_error_refuses_text(code: str) -> None:
    with pytest.raises(ValueError, match="lower-case words"):
        JobError(code)
