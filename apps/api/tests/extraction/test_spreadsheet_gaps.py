"""QA pass on M1 PR 5: extraction paths the T7-T11 tests left unexercised."""

import pytest
import structlog

from app.extraction import checks as checks_module
from app.llm.fake import FakeResponse
from app.llm.prompts import load_prompt
from tests.extraction.test_spreadsheet import STANDARD, mapped, run

# extract_po/v1 as rewritten in place by Q-PRICE-NOTATION-NAMES and Q-PR7-9 (owner,
# 2026-11-29: rules 15-18 name the header fields, notes and description, and put text that
# is not visible in no field; Q15 allows it: no extraction stored and no eval baseline yet).
# Previous hashes:
# - d0419a6e4fb4511b1d6e778d5d211a995973a3b527a7a3847535c10171935c17 (PR 3, 63bc609);
# - 5913a350009f7e31fb97ac87601d059fbc1a972492e30afd1cee37a5c9fae231 (1f3d276, before the
#   `sec` L fix to rule 14's "Per" column);
# - b46c228e6b38848346fcbcba6a74eb728ad78b33379e48a9e0a3d5af52586f6d (M1-PRICE-NOTATION,
#   8242696, before rules 15-17);
# - a5e52015832792d07c26ed4d6fdce975fa80e98ba2a11320e3454d4304fd2724 (b5aec8b, before the
#   review fixes: defined close variants, delivery/shipping instructions, rule 17 for
#   orders without a table, rule 18 on text that is not visible);
# - 9a609ca0479f47666bed8342a0a87552eb7c0c884b9f27ceb6c59ee222d133b6 (66d01ba, before rule
#   16 also joined lines wrapped by hand in mid-sentence, as in an email).
# Refactors of the call path or of `parse_prompt` may not change it; the replay cassettes
# (PR 7) and every stored extraction records it. From the PR 9 baseline on, v1 is immutable.
EXTRACT_PO_V1_SHA256 = "605c788c23ff50762a16e720be3d6d80a0ecead332805a9b1942818bcb90f67c"

# extract_po/v2 (docs/plans/m1-prompt-v2.md D1, owner 2026-12-06): the default since prompt
# v2 T5 (`extract.PROMPT_VERSION`). Immutable once a baseline uses it, like v1. No
# baseline used it before. Previous hashes, never committed as recordings:
# - 2d5a2b7, before the `sec` T7 M1/M2 rule 19 wording:
#   c0ce731f5e4214a776eaf92fa4d78501c830bfea947fd62019189d96a56e6810
# - d1f0528, live run 47680535008, failed the D10 gate; rule 5 fixed after the T9 stop:
#   f62a8dd75c4c3549f906fa39204f8fd5470b5e96938ab569fd29b9588088b09f
EXTRACT_PO_V2_SHA256 = "4bbe73126a4570f0d835f65c39d6447b41fa160a7190a0af05c7693b7408ad62"


# map_columns/v1 as committed (pinned in M1 PR 8 T3, no prompt change): `--record`
# refuses to record with any other hash (`evals.recordings.RECORDING_PROMPTS`).
MAP_COLUMNS_V1_SHA256 = "febaeb06ff5b7633272473bf21ad4dd6edcc527581afa5fce897bcdb679afe46"


def test_the_extract_po_prompt_hash_is_pinned() -> None:
    assert load_prompt("extract_po", 1).sha256 == EXTRACT_PO_V1_SHA256


def test_the_extract_po_v2_prompt_hash_is_pinned() -> None:
    assert load_prompt("extract_po", 2).sha256 == EXTRACT_PO_V2_SHA256


def test_the_map_columns_prompt_hash_is_pinned() -> None:
    assert load_prompt("map_columns", 1).sha256 == MAP_COLUMNS_V1_SHA256


async def test_a_grounding_crash_keeps_the_spreadsheet_extraction_and_its_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # As for `extract_po` (`sec` M1): a bug in the flag-only self-check must not lose
    # the billed mapping call or the extraction built from the cells.
    def boom(*_args: object) -> None:
        raise ArithmeticError("boom 00123-A")

    monkeypatch.setattr(checks_module, "check_grounding", boom)
    with structlog.testing.capture_logs() as logs:
        result = await run(STANDARD, FakeResponse(mapped()))

    assert result.status == "extracted"
    assert result.extraction is not None
    assert len(result.extraction.lines) == 2
    assert result.grounding_checked is False
    # The footer total is listed as a skipped row (owner, M4), and the extraction is
    # marked not verified (M1 extraction-checks D4); nothing else.
    assert [w.code for w in result.warnings] == ["rows_skipped", "not_verified_against_source"]
    assert [(c.purpose, c.attempt) for c in result.calls] == [("map_columns", 1)]
    [failed] = [line for line in logs if line["event"] == "extraction.grounding_failed"]
    assert failed["error_type"] == "ArithmeticError"
    assert "00123-A" not in repr(logs)  # neither the cell nor the exception message


async def test_a_source_text_crash_keeps_the_extraction_and_its_calls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `sec` L4: building the sheet's text for the checks is guarded like a check.
    from app.extraction import spreadsheet

    def boom(*_args: object) -> None:
        raise ValueError("boom 00123-A")

    monkeypatch.setattr(spreadsheet, "source_text", boom)
    with structlog.testing.capture_logs() as logs:
        result = await run(STANDARD, FakeResponse(mapped()))

    assert result.status == "extracted"
    assert result.extraction is not None
    assert result.grounding_checked is False
    assert [(c.purpose, c.attempt) for c in result.calls] == [("map_columns", 1)]
    assert [(w.code, w.path) for w in result.warnings if w.code != "rows_skipped"] == [
        ("not_verified_against_source", "document"),
        ("check_failed", "checks.source_text"),
    ]
    [failed] = [line for line in logs if line["event"] == "extraction.check_failed"]
    assert (failed["check"], failed["error_type"]) == ("source_text", "ValueError")
    assert "00123-A" not in repr(logs)
