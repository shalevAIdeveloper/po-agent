"""What a run's outcome code means for its job (ADR 0013 "Error classes", plan Q-PR12-10).

Every code a run can end with has exactly one class:
  - transient: requeued with backoff, counts the attempt; the last attempt ends final;
  - final: job and document failed with the code, never re-run;
  - configuration: nothing was billed; requeued in 15 min with the attempt given back;
  - deferred: the org's spend cap; requeued at the next UTC midnight, attempt given back.

Codes are stored in jobs.last_error and documents.error_code, so they are fixed strings
(`^[a-z_]{1,64}$`), never exception text. An unknown code is a bug: the run ends
`internal_error`.
"""

import re
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Final, get_args

from app.extraction.inputs.errors import InputErrorCode
from app.extraction.structured_call import FailureCode
from app.llm.errors import TRANSIENT_CODES


class ErrorClass(StrEnum):
    TRANSIENT = "transient"
    FINAL = "final"
    CONFIGURATION = "configuration"
    DEFERRED = "deferred"


CODE_PATTERN: Final = re.compile(r"[a-z_]{1,64}")

INTERNAL_ERROR: Final = "internal_error"
DB_UNAVAILABLE: Final = "db_unavailable"
REQUEUE_LIMIT_REACHED: Final = "requeue_limit_reached"
SPEND_LIMIT_REACHED: Final = "spend_limit_reached"

_TRANSIENT: Final = frozenset({*TRANSIENT_CODES, DB_UNAVAILABLE, "storage_unavailable"})
# storage_auth (Q-PR14-13): the worker's secret key was refused (401/403): a key problem,
# never the user's file, so the document is never failed for it.
STORAGE_AUTH: Final = "storage_auth"
_CONFIGURATION: Final = frozenset({"llm_auth", "llm_config", STORAGE_AUTH})
_DEFERRED: Final = frozenset({SPEND_LIMIT_REACHED})
_FINAL: Final = frozenset(
    {
        # May have been generated and billed (ADR 0011): a person decides, never a retry.
        "llm_timeout",
        "llm_bad_request",
        "llm_provider_error",
        # Replay only, never a live call; a missing cassette won't appear by waiting.
        "llm_replay_miss",
        *get_args(FailureCode),  # schema_validation_failed, llm_refusal, llm_truncated
        *get_args(InputErrorCode),  # every parse code (ADR 0012)
        "source_mismatch",
        "source_missing",
        INTERNAL_ERROR,
        # The requeue cap (jobs.requeues, M1 PR 12 D1a).
        REQUEUE_LIMIT_REACHED,
    }
)

# Codes the DB's status guards refuse from po_worker: claim_job writes lease_expired,
# confirm_upload upload_mismatch (ADR 0014). A run ending with one would be refused (42501),
# stay `running` and be re-run after its lease, paying again (`sec` PR 12 M-1). So they have
# no class here: a step returning one ends `internal_error`.
NOT_WORKER_CODES: Final = frozenset({"lease_expired", "upload_mismatch"})

CLASSES: Final[Mapping[str, ErrorClass]] = MappingProxyType(
    {
        **dict.fromkeys(_TRANSIENT, ErrorClass.TRANSIENT),
        **dict.fromkeys(_FINAL, ErrorClass.FINAL),
        **dict.fromkeys(_CONFIGURATION, ErrorClass.CONFIGURATION),
        **dict.fromkeys(_DEFERRED, ErrorClass.DEFERRED),
    }
)


class UnknownErrorCodeError(ValueError):
    """A code with no class: a bug in the step. The run ends `internal_error`."""


def classify(code: str) -> ErrorClass:
    try:
        return CLASSES[code]
    except KeyError:
        raise UnknownErrorCodeError("unknown outcome code") from None


class JobError(Exception):
    """A step's failure with a stable code. `str(error)` is the code, nothing else."""

    def __init__(self, code: str) -> None:
        if not CODE_PATTERN.fullmatch(code):
            raise ValueError("job error codes are lower-case words")
        super().__init__(code)
        self.code = code
