"""Recording layout, run.json, the record guard (M1-REC) and replay (M1 PR 7 T6)."""

import asyncio
import json
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from app.extraction.pipeline import extract_parsed
from app.extraction.structured_call import ExtractionCallError
from app.llm.fake import ReplayLLMClient
from evals import recordings
from evals.cases import Case
from evals.run import FIXTURES_DIR
from tests.evals import builders
from tests.evals.replay_support import RUN_SETTINGS, oracle_answer, record
from tests.evals.support import parsed

_REPO_ROOT = Path(__file__).resolve().parents[4]
_EMAIL = "eml_plain_inline_table"
_SHEET = "csv_semicolon_delimiter"


def _public(name: str) -> Case:
    return Case(name, FIXTURES_DIR / name, private=False)


@pytest.mark.parametrize("name", [_EMAIL, _SHEET])
def test_a_recorded_case_replays_from_its_own_folder(name: str, tmp_path: Path) -> None:
    folder = recordings.case_dir(tmp_path, _public(name))
    recorded = record(parsed(name), [oracle_answer(name)], folder)
    assert recorded.status == "extracted"
    assert len(list(folder.glob("*.json"))) == 1

    replayed = asyncio.run(
        extract_parsed(ReplayLLMClient(folder), parsed(name), RUN_SETTINGS.pipeline())
    )

    assert replayed.status == "extracted"
    assert replayed.extraction == recorded.extraction
    assert replayed.warnings == recorded.warnings
    assert recordings.has_recording(tmp_path, _public(name))


def test_the_cassette_holds_no_prompt_and_no_key(tmp_path: Path) -> None:
    folder = tmp_path / _EMAIL
    record(parsed(_EMAIL), [oracle_answer(_EMAIL)], folder)
    (cassette,) = folder.glob("*.json")
    data = json.loads(cassette.read_text(encoding="utf-8"))
    assert cassette.stem == data["fingerprint"]
    assert "system" not in data and "content" not in data
    assert data["model"] == "claude-test-extract"


def test_a_missing_case_folder_is_a_replay_miss(tmp_path: Path) -> None:
    other = recordings.case_dir(tmp_path, _public(_SHEET))
    record(parsed(_SHEET), [oracle_answer(_SHEET)], other)
    missing = recordings.case_dir(tmp_path, _public(_EMAIL))

    assert not recordings.has_recording(tmp_path, _public(_EMAIL))
    with pytest.raises(ExtractionCallError) as caught:
        asyncio.run(
            extract_parsed(ReplayLLMClient(missing), parsed(_EMAIL), RUN_SETTINGS.pipeline())
        )
    assert caught.value.error.code == "llm_replay_miss"


def test_other_settings_than_the_recording_run_miss(tmp_path: Path) -> None:
    folder = tmp_path / _EMAIL
    record(parsed(_EMAIL), [oracle_answer(_EMAIL)], folder)
    other = RUN_SETTINGS.model_copy(
        update={"extraction": RUN_SETTINGS.extraction.model_copy(update={"effort": "high"})}
    )

    with pytest.raises(ExtractionCallError):
        asyncio.run(extract_parsed(ReplayLLMClient(folder), parsed(_EMAIL), other.pipeline()))


def test_a_private_case_reads_only_recordings_private(tmp_path: Path) -> None:
    private = Case(_EMAIL, tmp_path / "fixtures" / "private" / _EMAIL, private=True)
    public = _public(_EMAIL)

    assert recordings.case_dir(tmp_path, private) == tmp_path / "private" / _EMAIL
    record(parsed(_EMAIL), [oracle_answer(_EMAIL)], recordings.case_dir(tmp_path, public))
    assert not recordings.has_recording(tmp_path, private)

    record(parsed(_EMAIL), [oracle_answer(_EMAIL)], recordings.case_dir(tmp_path, private))
    assert recordings.has_recording(tmp_path, private)


def test_an_empty_folder_or_one_with_no_cassette_is_no_recording(tmp_path: Path) -> None:
    folder = recordings.case_dir(tmp_path, _public(_EMAIL))
    folder.mkdir(parents=True)
    assert not recordings.has_recording(tmp_path, _public(_EMAIL))
    (folder / "notes.txt").write_text("x", encoding="utf-8")
    (folder / "sub.json").mkdir()
    assert not recordings.has_recording(tmp_path, _public(_EMAIL))
    (folder / "a.json").write_text("{}", encoding="utf-8")
    assert recordings.has_recording(tmp_path, _public(_EMAIL))


def test_a_symlinked_recording_folder_does_not_count(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.json").write_text("{}", encoding="utf-8")
    root = tmp_path / "recordings"
    root.mkdir()
    try:
        (root / _EMAIL).symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symlinks")
    assert not recordings.has_recording(root, _public(_EMAIL))


def test_run_json_round_trips_and_holds_settings_only(tmp_path: Path) -> None:
    assert recordings.read_run(tmp_path) is None

    recordings.write_run(tmp_path, RUN_SETTINGS)

    assert recordings.read_run(tmp_path) == RUN_SETTINGS
    data = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert data == {
        "recordings_version": 1,
        "extraction": {
            "model": "claude-test-extract",
            "max_output_tokens": 16000,
            "effort": "medium",
        },
        "mapping": {"model": "claude-test-map", "max_output_tokens": 4000, "effort": None},
    }
    pipeline = RUN_SETTINGS.pipeline()
    assert pipeline.extraction.model == "claude-test-extract"
    assert pipeline.mapping.effort is None


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"recordings_version": 2}',
        '{"recordings_version": 1, "extraction": {}, "mapping": {}}',
        json.dumps({**RUN_SETTINGS.model_dump(mode="json"), "api_key": "SECRET-VALUE"}),
    ],
)
def test_an_invalid_run_json_is_refused_without_echoing_it(content: str, tmp_path: Path) -> None:
    (tmp_path / "run.json").write_text(content, encoding="utf-8")

    with pytest.raises(recordings.RecordingsError) as caught:
        recordings.read_run(tmp_path)

    assert str(caught.value) == "recordings/run.json is invalid"
    assert caught.value.__cause__ is None


def test_replay_settings_never_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_EXTRACTION_MODEL", "claude-from-env")
    assert RUN_SETTINGS.pipeline().extraction.model == "claude-test-extract"


# --- run.json and recording folders: links and sizes (sec L) --------------------------------


def test_an_oversized_run_json_is_refused_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recordings.write_run(tmp_path, RUN_SETTINGS)
    size = (tmp_path / "run.json").stat().st_size
    monkeypatch.setattr(recordings, "MAX_RUN_FILE_BYTES", size - 1)
    with pytest.raises(recordings.RecordingsError, match="invalid"):
        recordings.read_run(tmp_path)
    monkeypatch.setattr(recordings, "MAX_RUN_FILE_BYTES", size)
    assert recordings.read_run(tmp_path) == RUN_SETTINGS


def test_a_symlinked_run_json_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    recordings.write_run(elsewhere, RUN_SETTINGS)
    root = tmp_path / "recordings"
    root.mkdir()
    try:
        (root / "run.json").symlink_to(elsewhere / "run.json")
    except OSError:
        pytest.skip("this account cannot create symlinks")
    with pytest.raises(recordings.RecordingsError):
        recordings.read_run(root)


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows only")
def test_a_junction_recording_folder_does_not_count(tmp_path: Path) -> None:
    import _winapi

    # Two targets: outside the recordings root, and another case's folder inside it
    # (that one passes the "resolves inside the root" check: only is_junction stops it).
    root = tmp_path / "recordings"
    root.mkdir()
    for target in (tmp_path / "elsewhere", root / "other_case"):
        target.mkdir(parents=True)
        (target / "a.json").write_text("{}", encoding="utf-8")
        link = root / _EMAIL
        _winapi.CreateJunction(str(target), str(link))
        assert link.is_junction()

        assert not recordings.has_recording(root, _public(_EMAIL))
        link.rmdir()  # removes the junction only


# --- the record guard (M1-REC) -------------------------------------------------------------


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """The guard reads run.FIXTURES_DIR / run.RECORDINGS_DIR itself (`sec` L)."""
    from evals import run

    rec = tmp_path / "recordings"
    monkeypatch.setattr(run, "RECORDINGS_DIR", rec)
    return FIXTURES_DIR, rec


def _cassette(rec: Path, case: Case) -> Path:
    return recordings.case_dir(rec, case) / f"{'0' * 64}.json"


def test_a_synthetic_committed_case_may_record_into_its_folder(roots: tuple[Path, Path]) -> None:
    _, rec = roots
    case = _public(_EMAIL)
    recordings.check_recordable(case, builders.meta(), _cassette(rec, case))


def test_the_guard_takes_no_roots_from_its_caller() -> None:
    import inspect

    assert list(inspect.signature(recordings.check_recordable).parameters) == [
        "case",
        "meta",
        "cassette",
    ]


@pytest.mark.parametrize(
    "where",
    [
        lambda rec: rec / _EMAIL / "sub" / "x.json",  # deeper than the case folder
        lambda rec: rec / "other_case" / "x.json",  # another case's folder
        lambda rec: rec / "x.json",  # the recordings root
        lambda rec: rec / "private" / _EMAIL / "x.json",  # the private tree
        lambda rec: rec.parent / "elsewhere" / _EMAIL / "x.json",
        lambda rec: rec / "other_case" / ".." / _EMAIL / "sub" / ".." / ".." / "x.json",
    ],
)
def test_a_cassette_must_sit_directly_in_its_case_folder(
    where: Callable[[Path], Path], roots: tuple[Path, Path]
) -> None:
    _, rec = roots
    with pytest.raises(recordings.RecordRefusedError, match="its own case folder"):
        recordings.check_recordable(_public(_EMAIL), builders.meta(), where(rec))


def test_a_private_case_may_only_record_under_recordings_private(
    roots: tuple[Path, Path], tmp_path: Path
) -> None:
    _, rec = roots
    private = Case("real_po", FIXTURES_DIR / "private" / "real_po", private=True)

    recordings.check_recordable(private, None, _cassette(rec, private))
    for target in (rec / "real_po" / "x.json", tmp_path / "elsewhere" / "x.json"):
        with pytest.raises(recordings.RecordRefusedError):
            recordings.check_recordable(private, None, target)


def test_a_public_case_without_synthetic_meta_is_refused(roots: tuple[Path, Path]) -> None:
    _, rec = roots
    case = _public(_EMAIL)
    with pytest.raises(recordings.RecordRefusedError, match="synthetic"):
        recordings.check_recordable(case, None, _cassette(rec, case))


def test_a_public_case_outside_the_committed_fixtures_is_refused(
    roots: tuple[Path, Path], tmp_path: Path
) -> None:
    _, rec = roots
    outside = Case("loose", tmp_path / "loose", private=False)
    in_private = Case("x", FIXTURES_DIR / "private" / "x", private=False)
    for case in (outside, in_private):
        with pytest.raises(recordings.RecordRefusedError, match="fixture"):
            recordings.check_recordable(case, builders.meta(), _cassette(rec, case))


def test_the_guard_follows_a_patched_fixtures_root(
    roots: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals import run

    _, rec = roots
    case = _public(_EMAIL)
    monkeypatch.setattr(run, "FIXTURES_DIR", tmp_path / "other_root")
    with pytest.raises(recordings.RecordRefusedError, match="fixture"):
        recordings.check_recordable(case, builders.meta(), _cassette(rec, case))


def test_git_ignores_private_cassettes() -> None:
    git = shutil.which("git")
    assert git
    path = f"apps/api/evals/recordings/private/real_po/{'0' * 64}.json"
    proc = subprocess.run(  # noqa: S603 - git found on PATH, fixed arguments
        [git, "check-ignore", "--no-index", path],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == path


# --- links on the way to a recording (sec delta M) -----------------------------------------


def _link(link: Path, target: Path, kind: str) -> None:
    """A directory link: a junction (Windows) or a symlink (skipped where refused)."""
    target.mkdir(parents=True, exist_ok=True)
    link.parent.mkdir(parents=True, exist_ok=True)
    if kind == "junction":
        if sys.platform != "win32":
            pytest.skip("junctions are Windows only")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
        return
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symlinks")


_PRIVATE = Case("real_po", FIXTURES_DIR / "private" / "real_po", private=True)


@pytest.mark.parametrize("kind", ["junction", "symlink"])
@pytest.mark.parametrize("linked", ["case_folder", "private_folder"])
def test_a_linked_private_folder_never_takes_a_recording(
    kind: str, linked: str, roots: tuple[Path, Path]
) -> None:
    # recordings/private/<case> -> recordings/pub/<case>, or recordings/private ->
    # recordings/pub: the resolved path is git-visible, the guard refuses it.
    _, rec = roots
    if linked == "case_folder":
        _link(rec / "private" / "real_po", rec / "pub" / "real_po", kind)
    else:
        _link(rec / "private", rec / "pub", kind)
    cassette = _cassette(rec, _PRIVATE)

    with pytest.raises(recordings.RecordRefusedError, match="symlink or junction"):
        recordings.check_recordable(_PRIVATE, None, cassette)
    (cassette.parent).mkdir(parents=True, exist_ok=True)
    cassette.write_text("{}", encoding="utf-8")
    assert not recordings.has_recording(rec, _PRIVATE)


@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_a_linked_public_case_folder_never_takes_a_recording(
    kind: str, roots: tuple[Path, Path]
) -> None:
    _, rec = roots
    case = _public(_EMAIL)
    _link(rec / _EMAIL, rec / "elsewhere_inside", kind)
    with pytest.raises(recordings.RecordRefusedError, match="symlink or junction"):
        recordings.check_recordable(case, builders.meta(), _cassette(rec, case))


def test_linked_below_walks_every_part_under_the_root(tmp_path: Path) -> None:
    root = tmp_path / "recordings"
    (root / "private" / "a").mkdir(parents=True)
    assert not recordings.linked_below(root, root / "private" / "a")
    assert not recordings.linked_below(root, root / "private" / "missing" / "x.json")
    assert recordings.linked_below(root, tmp_path / "elsewhere" / "a")
