"""The committed recordings and baseline (M1 PR 9): imported unedited from the owner's
evals-live run, checked here without a replay (fast).

Layout as the import checked it (plan D6 step 3): `run.json` plus one folder per committed
public case, each holding `<fingerprint>.json` cassettes; no link, nothing private, no
file over 2 MiB. Every cassette loads with the replay key set, is named by its own
fingerprint and was made with a pinned prompt and the `run.json` model. The baseline is
usable for the committed fixtures and agrees with `run.json`.
"""

import re
from pathlib import Path

import pytest

from app.extraction import extract
from app.llm.fake import MAX_CASSETTE_BYTES, _load_cassette
from evals import baseline as baselines
from evals import cases as case_files
from evals import recordings
from evals.generate.cases import by_name
from evals.run import BASELINE_PATH, FIXTURES_DIR, RECORDINGS_DIR, _discover

MIN_CASES = 89  # the v2 baseline (prompt v2 T9); 85 in the first (M1 PR 9)
_CASSETTE_PATH = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}/[0-9a-f]{64}\.json$")
# Anything that looks like a key or a machine path must never be in a committed file.
_FORBIDDEN = ("sk-ant-", "LLM_API_KEY", "/home/", "/Users/", "\\Users\\", "C:\\")


def _files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if not p.is_dir())


def _cassettes() -> list[Path]:
    return [p for p in _files(RECORDINGS_DIR) if p.name != recordings.RUN_FILE]


@pytest.fixture(scope="module")
def run_settings() -> recordings.RunSettings:
    settings = recordings.read_run(RECORDINGS_DIR)
    assert settings is not None
    return settings


def test_the_layout_is_run_json_and_one_folder_per_committed_case() -> None:
    assert RECORDINGS_DIR.is_dir() and not RECORDINGS_DIR.is_symlink()
    paths = [p.relative_to(RECORDINGS_DIR).as_posix() for p in _files(RECORDINGS_DIR)]

    assert recordings.RUN_FILE in paths
    assert [p for p in paths if p != recordings.RUN_FILE and not _CASSETTE_PATH.match(p)] == []
    assert not any(p.is_symlink() for p in RECORDINGS_DIR.rglob("*"))
    assert not (RECORDINGS_DIR / recordings.PRIVATE_DIRNAME).exists()
    folders = sorted(p.name for p in RECORDINGS_DIR.iterdir() if p.is_dir())
    committed = sorted(c.name for c in _discover(FIXTURES_DIR, False))
    assert folders == committed == sorted(by_name())
    assert all(p.stat().st_size <= MAX_CASSETTE_BYTES for p in _files(RECORDINGS_DIR))


def test_run_json_pins_the_recording_prompts(run_settings: recordings.RunSettings) -> None:
    assert run_settings.prompts == recordings.RECORDING_PROMPTS == recordings.current_prompts()
    assert run_settings.mapping.effort is None


def test_every_cassette_loads_and_is_named_by_its_fingerprint(
    run_settings: recordings.RunSettings,
) -> None:
    models = {
        f"extract_po/v{extract.PROMPT_VERSION}": run_settings.extraction.model,
        "map_columns/v1": run_settings.mapping.model,
    }
    cassettes = _cassettes()
    assert cassettes
    for path in cassettes:
        cassette = _load_cassette(path.read_bytes())
        assert cassette is not None, path.relative_to(RECORDINGS_DIR).as_posix()
        assert cassette["fingerprint"] == path.stem
        assert cassette["prompt_version"] in models
        assert cassette["model"] == models[cassette["prompt_version"]]


def test_no_committed_eval_file_holds_a_key_or_a_machine_path() -> None:
    for path in [*_files(RECORDINGS_DIR), BASELINE_PATH]:
        text = path.read_text(encoding="utf-8")
        for needle in _FORBIDDEN:
            assert needle not in text, (path.name, needle)


def test_the_baseline_is_usable_and_matches_the_recordings(
    run_settings: recordings.RunSettings,
) -> None:
    baseline = baselines.load(BASELINE_PATH)
    root = FIXTURES_DIR.resolve()
    loaded = [case_files.load(case, root) for case in _discover(FIXTURES_DIR, False)]

    baselines.check_usable(baseline, case_files.fixture_set_sha256(loaded))
    assert baseline.mode == "replay"
    assert baseline.case_count == len(loaded) == len(by_name())
    # A floor: shrinking the eval set is an explicit change here, not just a regenerated
    # registry and baseline (PR 9 `sec` L2).
    assert baseline.case_count >= MIN_CASES
    assert {p.prompt_version: p.sha256 for p in baseline.prompts} == run_settings.prompts
    assert baseline.models.extraction == run_settings.extraction.model
    assert baseline.models.mapping == run_settings.mapping.model
    assert baseline.calls == len(_cassettes())
    assert baseline.failed_cases == 0
    text = BASELINE_PATH.read_text(encoding="utf-8")
    assert [c.case.name for c in loaded if c.case.name in text] == []
