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
from evals.cases import Case, LoadedCase
from evals.generate.meta import CaseMeta
from evals.run import FIXTURES_DIR
from tests.evals import builders
from tests.evals.replay_support import (
    RUN_SETTINGS,
    oracle_answer,
    record,
    write_run_file,
)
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


def test_run_json_round_trips_and_holds_settings_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from evals import run

    monkeypatch.setattr(run, "RECORDINGS_DIR", tmp_path)
    assert recordings.read_run(tmp_path) is None

    recordings.write_run(RUN_SETTINGS)

    assert recordings.read_run(tmp_path) == RUN_SETTINGS
    data = json.loads((tmp_path / "run.json").read_text(encoding="utf-8"))
    assert data == {
        "recordings_version": 1,
        "prompts": recordings.RECORDING_PROMPTS,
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
    write_run_file(tmp_path, RUN_SETTINGS)
    size = (tmp_path / "run.json").stat().st_size
    monkeypatch.setattr(recordings, "MAX_RUN_FILE_BYTES", size - 1)
    with pytest.raises(recordings.RecordingsError, match="invalid"):
        recordings.read_run(tmp_path)
    monkeypatch.setattr(recordings, "MAX_RUN_FILE_BYTES", size)
    assert recordings.read_run(tmp_path) == RUN_SETTINGS


def test_a_symlinked_run_json_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    write_run_file(elsewhere, RUN_SETTINGS)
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


# --- pinned prompts, the guarded writers and the preflight (M1 PR 8 T3) --------------------


def test_the_recording_pins_equal_the_test_literals_and_the_loaded_prompts() -> None:
    from app.extraction import extract
    from tests.extraction.test_spreadsheet_gaps import (
        EXTRACT_PO_V2_SHA256,
        MAP_COLUMNS_V1_SHA256,
    )

    # Prompt v2 T5: v2 is the only extract_po a recording may be made with (keeping v1
    # here too would itself be a 12: `unpinned_prompts` compares the union).
    assert extract.PROMPT_VERSION == 2
    assert recordings.RECORDING_PROMPTS == {
        "extract_po/v2": EXTRACT_PO_V2_SHA256,
        "map_columns/v1": MAP_COLUMNS_V1_SHA256,
    }
    assert recordings.current_prompts() == recordings.RECORDING_PROMPTS
    assert recordings.unpinned_prompts() == []


def test_an_unpinned_prompt_is_named_with_short_hashes_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(recordings.RECORDING_PROMPTS, "map_columns/v1", "a" * 64)

    loaded = recordings.current_prompts()["map_columns/v1"]
    assert recordings.unpinned_prompts() == [
        f"map_columns/v1 loaded {loaded[:12]} pinned {'a' * 12}"
    ]


def test_run_json_records_the_prompts_and_refuses_bad_ones() -> None:
    assert RUN_SETTINGS.prompts == recordings.RECORDING_PROMPTS
    data = RUN_SETTINGS.model_dump(mode="json")
    for prompts in ({"extract_po/v1": "short"}, {"../x": "0" * 64}):
        with pytest.raises(ValueError):
            recordings.RunSettings.model_validate({**data, "prompts": prompts})
    without = {k: v for k, v in data.items() if k != "prompts"}
    with pytest.raises(ValueError):
        recordings.RunSettings.model_validate(without)


def test_write_run_takes_no_path_and_writes_only_into_the_runners_root(
    roots: tuple[Path, Path],
) -> None:
    import inspect

    _, rec = roots
    assert list(inspect.signature(recordings.write_run).parameters) == ["settings"]

    recordings.write_run(RUN_SETTINGS)
    recordings.write_run(RUN_SETTINGS)  # the same bytes again: left as it is

    assert recordings.read_run(rec) == RUN_SETTINGS
    assert [p.name for p in rec.iterdir()] == ["run.json"]


def test_write_run_refuses_a_run_json_with_other_settings(roots: tuple[Path, Path]) -> None:
    _, rec = roots
    other = RUN_SETTINGS.model_copy(
        update={"extraction": RUN_SETTINGS.extraction.model_copy(update={"effort": "high"})}
    )
    write_run_file(rec, other)
    before = (rec / "run.json").read_bytes()

    with pytest.raises(recordings.RecordRefusedError, match="other settings"):
        recordings.write_run(RUN_SETTINGS)

    assert (rec / "run.json").read_bytes() == before


@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_a_linked_recordings_folder_takes_no_run_json_and_no_cassette(
    kind: str, roots: tuple[Path, Path], tmp_path: Path
) -> None:
    _, rec = roots
    target = tmp_path / "elsewhere"
    _link(rec, target, kind)
    case = _public(_EMAIL)

    with pytest.raises(recordings.RecordRefusedError, match="symlink or junction"):
        recordings.write_run(RUN_SETTINGS)
    with pytest.raises(recordings.RecordRefusedError, match="symlink or junction"):
        recordings.check_recordable(case, builders.meta(), _cassette(rec, case))

    assert list(target.iterdir()) == []


def test_write_run_refuses_a_symlinked_run_json(roots: tuple[Path, Path], tmp_path: Path) -> None:
    _, rec = roots
    rec.mkdir()
    target = tmp_path / "target.json"
    target.write_text(recordings.run_text(RUN_SETTINGS), encoding="utf-8")
    try:
        (rec / "run.json").symlink_to(target)
    except OSError:
        pytest.skip("this account cannot create symlinks")

    with pytest.raises(recordings.RecordRefusedError, match="symlink or junction"):
        recordings.write_run(RUN_SETTINGS)


def _loaded(case: Case, meta: CaseMeta | None) -> LoadedCase:
    # The preflight reads only the case and its meta.
    return LoadedCase(case=case, source=case.path / "source.eml", meta=meta, expected=None)  # type: ignore[arg-type]


def test_the_preflight_passes_synthetic_committed_and_private_cases_and_writes_nothing(
    roots: tuple[Path, Path],
) -> None:
    _, rec = roots
    loaded = [_loaded(_public(_EMAIL), builders.meta()), _loaded(_PRIVATE, None)]

    assert recordings.preflight_record(loaded, RUN_SETTINGS) == []
    assert not rec.exists()


def test_the_preflight_refuses_every_case_the_guard_would_refuse(
    roots: tuple[Path, Path], tmp_path: Path
) -> None:
    _, rec = roots
    not_synthetic = _loaded(_public(_SHEET), None)
    outside = _loaded(Case("loose", tmp_path / "loose", private=False), builders.meta())
    in_private = _loaded(Case("x", FIXTURES_DIR / "private" / "x", private=False), builders.meta())
    existing = _loaded(_public("pdf_grid_basic"), builders.meta())
    (rec / "pdf_grid_basic").mkdir(parents=True)
    good = _loaded(_public(_EMAIL), builders.meta())

    refused = recordings.preflight_record(
        [not_synthetic, outside, in_private, existing, good], RUN_SETTINGS
    )

    assert [c.name for c in refused] == [_SHEET, "loose", "x", "pdf_grid_basic"]
    assert [p.name for p in rec.iterdir()] == ["pdf_grid_basic"]


@pytest.mark.parametrize("kind", ["junction", "symlink"])
def test_the_preflight_refuses_a_private_case_steered_to_a_public_folder(
    kind: str, roots: tuple[Path, Path]
) -> None:
    _, rec = roots
    _link(rec / "private", rec / "pub", kind)

    refused = recordings.preflight_record([_loaded(_PRIVATE, None)], RUN_SETTINGS)

    assert refused == [_PRIVATE]
    assert list((rec / "pub").iterdir()) == []


def test_the_preflight_refuses_a_run_json_with_other_settings(roots: tuple[Path, Path]) -> None:
    _, rec = roots
    other = RUN_SETTINGS.model_copy(
        update={"mapping": RUN_SETTINGS.mapping.model_copy(update={"model": "claude-other"})}
    )
    write_run_file(rec, other)
    case = _loaded(_public(_EMAIL), builders.meta())

    with pytest.raises(recordings.RecordRefusedError, match="other settings"):
        recordings.preflight_record([case], RUN_SETTINGS)
    write_run_file(rec, RUN_SETTINGS)
    assert recordings.preflight_record([case], RUN_SETTINGS) == []


def test_record_client_writes_into_the_case_folder_through_the_guard(
    roots: tuple[Path, Path],
) -> None:
    from app.llm.fake import FakeLLMClient, FakeResponse
    from evals.run import complete

    _, rec = roots
    case = _public(_EMAIL)
    inner = FakeLLMClient([FakeResponse(raw_output=oracle_answer(_EMAIL))])
    client = recordings.record_client(case, builders.meta(), inner)

    result = complete(extract_parsed(client, parsed(_EMAIL), RUN_SETTINGS.pipeline()))

    assert result.status == "extracted"
    assert len(list((rec / _EMAIL).glob("*.json"))) == 1


@pytest.mark.parametrize("synthetic", [None, False])
def test_record_client_refuses_and_writes_no_file_and_no_folder(
    synthetic: bool | None, roots: tuple[Path, Path]
) -> None:
    from app.llm.fake import FakeLLMClient, FakeResponse
    from evals.run import complete

    _, rec = roots
    meta = None if synthetic is None else builders.meta().model_copy(update={"synthetic": False})
    inner = FakeLLMClient([FakeResponse(raw_output=oracle_answer(_EMAIL))])
    client = recordings.record_client(_public(_EMAIL), meta, inner)

    # A refusal is not a transport error: never wrapped into an ExtractionCallError.
    with pytest.raises(recordings.RecordRefusedError, match="synthetic"):
        complete(extract_parsed(client, parsed(_EMAIL), RUN_SETTINGS.pipeline()))

    assert len(inner.requests) == 1  # the answer came back, its write was refused
    assert not rec.exists()


def test_only_record_client_builds_a_recording_client_in_the_evals_package() -> None:
    package = Path(recordings.__file__).resolve().parent
    counts = {
        p.relative_to(package).as_posix(): p.read_text(encoding="utf-8").count(
            "RecordingLLMClient("
        )
        for p in package.rglob("*.py")
    }
    assert {name: n for name, n in counts.items() if n} == {"recordings.py": 1}
    source = (package / "recordings.py").read_text(encoding="utf-8")
    body = source[source.index("def record_client(") :]
    assert body.index("RecordingLLMClient(") < body.index("\ndef ")
    for name in ("run.py", "live.py"):
        path = package / name
        if path.exists():
            assert "RecordingLLMClient" not in path.read_text(encoding="utf-8")
