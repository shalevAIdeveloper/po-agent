"""Every eval run keys `document_id` with one fixed, public salt (M1 PR 9b).

Production draws a fresh random salt per extraction; a recording made that way could
never replay. Record, replay and live all go through `evals.recordings.eval_pipeline`.
"""

import ast
from pathlib import Path

from app.config import Settings
from app.extraction.extract import DocumentInput, document_id
from app.extraction.pipeline import pipeline_settings
from app.llm.types import TextPart
from evals import live, recordings
from tests.evals.replay_support import RUN_SETTINGS
from tests.evals.support import parsed

APP = Path(__file__).resolve().parents[2] / "app"


def test_replay_and_record_use_the_constant() -> None:
    assert RUN_SETTINGS.pipeline().document_salt == recordings.EVAL_DOCUMENT_SALT
    assert "document_salt" not in repr(RUN_SETTINGS.pipeline())


def test_a_live_pipeline_is_keyed_like_a_replay_one() -> None:
    settings = Settings(
        _env_file=None,
        llm_extraction_model=RUN_SETTINGS.extraction.model,
        llm_mapping_model=RUN_SETTINGS.mapping.model,
        llm_max_output_tokens=RUN_SETTINGS.extraction.max_output_tokens,
        llm_effort="medium",
    )
    live_pipeline = recordings.eval_pipeline(pipeline_settings(settings))
    assert live_pipeline == RUN_SETTINGS.pipeline()


def test_an_eval_case_gives_the_same_id_and_fingerprint_every_time() -> None:
    document = parsed("scan_png_screenshot")
    pipeline = RUN_SETTINGS.pipeline()
    requests = [live.first_request(document, pipeline) for _ in range(3)]
    assert all(request is not None for request in requests)
    fingerprints = {request.fingerprint() for request in requests if request is not None}
    assert len(fingerprints) == 1
    expected = document_id(document.to_document_input(), salt=recordings.EVAL_DOCUMENT_SALT)
    for request in requests:
        assert request is not None
        last = request.content[-1]
        assert isinstance(last, TextPart) and f"</document_{expected}>" in last.text


def test_the_evals_document_id_is_pinned() -> None:
    # Changing the constant or document_id's payload makes every recording miss.
    document = DocumentInput(text="PO 4500012345")
    assert document_id(document, salt=recordings.EVAL_DOCUMENT_SALT) == (
        "b5865d4aae4950d8ff84223221b5eb95"
    )


def test_the_app_never_uses_the_evals_constant() -> None:
    value = recordings.EVAL_DOCUMENT_SALT.decode("ascii")
    for path in APP.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert value not in source, path
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("evals"), path
            elif isinstance(node, ast.Import):
                assert not any(alias.name.startswith("evals") for alias in node.names), path
