"""The web's copies stay equal to the API's sources (M1 PR 15, plan D3, Q-PR15-8).

The upload-refusal sentences for input codes are the owner's (`inputs/messages.py`); the
web keeps a verbatim copy in JSON so it needs no API call to show one.
"""

import json
from pathlib import Path

from app.extraction.inputs.messages import MESSAGES

WEB = Path(__file__).resolve().parents[2] / "web"
INPUT_MESSAGES = WEB / "src" / "lib" / "documents" / "upload-input-messages.json"


def test_the_web_input_sentences_equal_the_owners() -> None:
    copied = json.loads(INPUT_MESSAGES.read_text(encoding="utf-8"))
    assert copied == dict(MESSAGES)


# ===== The web e2e's scripted fake (plan D4, Q-PR15-4) =====
FAKE_SCRIPT = WEB / "e2e" / "fixtures" / "fake-llm.json"
E2E_CASE = Path(__file__).resolve().parents[1] / "evals" / "fixtures" / "pdf_grid_basic"
PLAYWRIGHT_CONFIG = WEB / "playwright.config.ts"


def test_the_e2e_script_answers_with_the_cases_expected_output() -> None:
    from app.llm.scripted import load_script

    script = json.loads(FAKE_SCRIPT.read_text(encoding="utf-8"))
    expected = json.loads((E2E_CASE / "expected.json").read_text(encoding="utf-8"))
    assert script == {"extract_po": expected}
    assert set(load_script(FAKE_SCRIPT)) == {"extract_po"}


def test_the_e2e_worker_uses_the_baseline_models() -> None:
    # Priced models, so the worker's settings check (exit 7) passes with the fake.
    baseline = json.loads(
        (E2E_CASE.parents[1] / "baseline.json").read_text(encoding="utf-8")
    )
    config = PLAYWRIGHT_CONFIG.read_text(encoding="utf-8")
    assert f'LLM_EXTRACTION_MODEL: "{baseline["models"]["extraction"]}"' in config
    assert f'LLM_MAPPING_MODEL: "{baseline["models"]["mapping"]}"' in config
