"""The sentence a user sees for each code a document can show (M1 PR 14, Q-PR14-8).

Fixed text per code: a sentence never carries anything from the file, the model or an
error (no name, no value). Every worker code, every input code (their sentences are the
owner's, `app/extraction/inputs/messages.py`), and the two codes only the DB writes
(`lease_expired`, `upload_mismatch`). The API returns it as `error_message`; PR 15 shows it
(wording reviewed by `ux-ui` there). Facts only, never advice (principle 4).
"""

from types import MappingProxyType
from typing import Final

from app.extraction.inputs.messages import MESSAGES as INPUT_MESSAGES

_TEMPORARY = "A temporary service problem interrupted reading this document."
_CONFIGURATION = (
    "Reading is paused because of a configuration problem on our side. It resumes "
    "automatically once it is fixed."
)

_DOCUMENT_MESSAGES: Final[dict[str, str]] = {
    # transient (retried with backoff; final at the last attempt)
    "llm_rate_limited": _TEMPORARY,
    "llm_unavailable": _TEMPORARY,
    "db_unavailable": _TEMPORARY,
    "storage_unavailable": _TEMPORARY,
    # configuration (requeued, the attempt given back)
    "llm_auth": _CONFIGURATION,
    "llm_config": _CONFIGURATION,
    "storage_auth": _CONFIGURATION,
    # deferred
    "spend_limit_reached": (
        "Your organization's daily reading limit was reached. This document will be read "
        "after midnight UTC."
    ),
    # final
    "llm_timeout": "Reading this document took too long and was stopped.",
    "llm_refusal": "This document couldn't be read automatically.",
    "llm_truncated": (
        "This document has more content than can be read at once. Split it and upload the parts."
    ),
    "schema_validation_failed": (
        "This document was read, but the result didn't pass validation, so nothing was extracted."
    ),
    "llm_bad_request": "This document couldn't be sent for reading.",
    "llm_provider_error": "The reading service returned an error for this document.",
    "llm_replay_miss": "This document couldn't be read in test mode.",
    "source_mismatch": "The stored file doesn't match the uploaded file, so it wasn't read.",
    "source_missing": "The uploaded file couldn't be found, so it wasn't read.",
    "internal_error": (
        "Something went wrong while reading this document. If it keeps happening, contact support."
    ),
    "requeue_limit_reached": (
        "This document couldn't be read because of a lasting configuration problem. Contact "
        "support."
    ),
    # written by the DB only (claim_job, confirm_upload)
    "lease_expired": "Reading this document was interrupted and didn't finish.",
    "upload_mismatch": "The uploaded file didn't arrive intact, so it wasn't read.",
}

MESSAGES: Final[MappingProxyType[str, str]] = MappingProxyType(
    {**_DOCUMENT_MESSAGES, **{str(code): text for code, text in INPUT_MESSAGES.items()}}
)


def document_error_message(code: str | None) -> str | None:
    """The sentence for a stored code; None for no code. An unknown code gets the
    internal_error sentence (a stored code always has one; a test enforces it)."""
    if code is None:
        return None
    return MESSAGES.get(code, MESSAGES["internal_error"])
