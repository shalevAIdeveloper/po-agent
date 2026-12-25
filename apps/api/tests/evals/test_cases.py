"""Loading a case and the fixture set hash (M1 PR 7 T7)."""

import shutil
from pathlib import Path

import pytest

from evals import cases
from evals.cases import Case
from evals.run import FIXTURES_DIR


def _copy(tmp_path: Path, *names: str) -> list[cases.LoadedCase]:
    root = tmp_path / "fixtures"
    loaded = []
    for name in names:
        shutil.copytree(FIXTURES_DIR / name, root / name)
        loaded.append(cases.load(Case(name, root / name, private=False), root.resolve()))
    return loaded


def test_every_committed_case_loads() -> None:
    root = FIXTURES_DIR.resolve()
    names = sorted(p.name for p in FIXTURES_DIR.iterdir() if p.is_dir() and p.name != "private")
    for name in names:
        loaded = cases.load(Case(name, FIXTURES_DIR / name, private=False), root)
        assert loaded.meta is not None and loaded.meta.synthetic is True
        assert loaded.source.name.startswith("source.")


def test_the_fixture_set_hash_ignores_order_and_follows_every_scored_file(tmp_path: Path) -> None:
    loaded = _copy(tmp_path, "pdf_grid_basic", "csv_money_formats")
    first = cases.fixture_set_sha256(loaded)
    assert cases.fixture_set_sha256(list(reversed(loaded))) == first
    assert len(first) == 64

    for name in ("expected.json", "meta.json", "source.pdf"):
        path = loaded[0].case.path / name
        before = path.read_bytes()
        path.write_bytes(before + b" ")
        assert cases.fixture_set_sha256(loaded) != first, name
        path.write_bytes(before)
    assert cases.fixture_set_sha256(loaded) == first
    assert cases.fixture_set_sha256(loaded[:1]) != first


def test_a_case_error_never_carries_the_file_content(tmp_path: Path) -> None:
    (loaded,) = _copy(tmp_path, "pdf_grid_basic")
    (loaded.case.path / "expected.json").write_text('{"SECRET-VALUE": 1}', encoding="utf-8")

    with pytest.raises(cases.CaseFileError) as caught:
        cases.load(loaded.case, (tmp_path / "fixtures").resolve())

    assert "SECRET-VALUE" not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize("name", ["expected.json", "meta.json"])
def test_an_oversized_case_file_is_refused_by_one_capped_read(
    name: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (loaded,) = _copy(tmp_path, "pdf_grid_basic")
    root = (tmp_path / "fixtures").resolve()
    size = (loaded.case.path / name).stat().st_size
    # No whole-file read and no separate size check (`sec` delta L).
    monkeypatch.setattr(Path, "read_bytes", lambda *_a, **_k: pytest.fail("whole-file read"))

    monkeypatch.setattr(cases, "MAX_JSON_BYTES", size - 1)
    with pytest.raises(cases.CaseFileError):
        cases.load(loaded.case, root)
    monkeypatch.setattr(cases, "MAX_JSON_BYTES", size)
    other = "meta.json" if name == "expected.json" else "expected.json"
    if (loaded.case.path / other).stat().st_size <= size:
        cases.load(loaded.case, root)  # exactly at the cap is fine
