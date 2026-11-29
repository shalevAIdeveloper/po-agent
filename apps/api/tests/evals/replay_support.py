"""Recording oracle answers for the replay tests (M1 PR 7): no key, no network.

A case is recorded with `RecordingLLMClient(FakeLLMClient)` through the real pipeline
(`extract_parsed`), so the cassettes have exactly the fingerprints replay asks for. The
answer is the truth: `expected.json` for `extract_po`, the case's oracle mapping
(`evals/generate/oracle.py`) for `map_columns`. These helpers write into tmp folders the
tests choose, so they pass a guard that allows every write (`allow_any_write`, test only);
the runner itself records only through `evals.recordings.record_client`.
"""

from pathlib import Path

from app.extraction.extract import ExtractionResult
from app.extraction.inputs import ParsedDocument
from app.extraction.pipeline import extract_parsed
from app.llm.fake import FakeLLMClient, FakeResponse, RecordingLLMClient
from evals import recordings
from evals.generate import oracle
from evals.generate.cases import by_name
from evals.generate.spec import SheetDoc
from evals.run import FIXTURES_DIR, complete

RUN_SETTINGS = recordings.RunSettings(
    recordings_version=1,
    prompts=recordings.current_prompts(),
    extraction=recordings.CallSettings(
        model="claude-test-extract", max_output_tokens=16000, effort="medium"
    ),
    mapping=recordings.CallSettings(model="claude-test-map", max_output_tokens=4000, effort=None),
)


def allow_any_write(_path: Path) -> None:
    """Test only: the record guard of these helpers, which write into tmp folders."""


def write_run_file(directory: Path, settings: recordings.RunSettings) -> None:
    """Test only: a `run.json` in any folder, with any content (`recordings.write_run`
    writes only `run.RECORDINGS_DIR/run.json`, through its guard)."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / recordings.RUN_FILE).write_text(
        recordings.run_text(settings), encoding="utf-8", newline="\n"
    )


def oracle_answer(name: str) -> str:
    """The model answer that equals the truth of committed case `name`."""
    document = by_name()[name].document
    if isinstance(document, SheetDoc):
        return oracle.column_mapping(document.oracle).model_dump_json()
    return (FIXTURES_DIR / name / "expected.json").read_text(encoding="utf-8")


def record(
    parsed: ParsedDocument,
    answers: list[str],
    directory: Path,
    settings: recordings.RunSettings = RUN_SETTINGS,
) -> ExtractionResult:
    """Run the pipeline once with scripted answers, writing a cassette per call."""
    fake = FakeLLMClient([FakeResponse(raw_output=answer) for answer in answers])
    client = RecordingLLMClient(fake, directory, before_write=allow_any_write)
    # No event loop (it would open a socket pair): the fakes never wait on anything.
    return complete(extract_parsed(client, parsed, settings.pipeline()))
