# Plan: `fix/baseline-exact` → `m1/engine` (OD3, M1-BASELINE-EXACT)

> Status: **approved by the owner 2026-12-17**: Q-BE-1 to Q-BE-5 as recommended. Q-BE-4 detail: the agent may run `--replay --write-baseline` itself (replay only, never `--live` or `--record`); if a re-write changes any accuracy number (header, line field, `document_type`, invented, correct-null, line F1 counts) it stops and shows the owner before committing; a change only in `cost_usd`, `latency_ms` or technical counts is allowed, with the diff in the PR body.
> Sources: `CLAUDE.md`; `docs/progress.md` (Follow-up M1-BASELINE-EXACT, line 373); `docs/plans/m1.md` (row line 153, OD3 line 368, OD17, "Integration branch" lines 397–412); `docs/plans/m1-pr15.md` item 3 (line 366); ADR 0015 (Gate, Baseline, Exit codes, note "a second baseline and the gate on the shared cases"); `apps/api/evals/{run.py,baseline.py,baseline.json,report.py,scoring.py,README.md}`; `apps/api/tests/evals/{test_run.py,test_baseline.py,test_report.py,test_replay_e2e.py}`; `.github/workflows/ci.yml`; `.github/pull_request_template.md`.

## 1. Goal and acceptance criteria
**Goal:** a gated replay (`--replay --fail-on-regression`) exits non-zero whenever the committed `baseline.json` is not what `--replay --write-baseline` would write today (stale or hand-edited, in either direction), not only when the replay is worse.

Acceptance (each is a test):
- A1. Committed repo: `uv run python -m evals.run --replay --fail-on-regression` exits 0, prints `gate: passed` (existing `test_ci_command_passes_on_the_committed_repo`; CI `evals` job green).
- A2. A baseline whose count is **looser** than the replay (e.g. `invented.numerator` 2 → 3, `lines.matched` lowered) → exit **41**.
- A3. A baseline whose count is **stricter** than the replay but within the 0.5 pp tolerance or in a reported-only count (e.g. `correct_null.numerator` +1, `header_accuracy.numerator` +1) → exit 41.
- A4. A baseline with a **changed denominator** (e.g. `invented.denominator` +1) → exit 41.
- A5. A real regression still exits **40** with today's exact message (regression takes precedence over a mismatch).
- A6. `--replay --write-baseline` over a stale baseline, then `--replay --fail-on-regression` → 0 (re-baseline by replay, Q-PR7-11).
- A7. Every 41 message is one stderr line with field paths and integer counts only: no document content, no case name, no prompt hash or model id value (`_DOC_MARKER` check).
- A8. `--include-private` with `--fail-on-regression` stays a usage error (2) before any comparison (Q-PR7-5).

## 2. Background: what the gate does today (evidence)
- **Order in `main`** (`apps/api/evals/run.py`): baseline load + `check_usable` at 444–451 → 23 (no file) / 24 (unusable: malformed, other `baseline_version`, `scoring_version`, `schema_version` or fixture set; `baseline.py:205–213`). Replay at 453–462. `regressions = baselines.gate(...)` at 468. Report + summary at 482–483. Exit 40 at 501–503.
- **The comparison** is `gate()` in `apps/api/evals/baseline.py:241–253`: a headline metric (header, line field, gated line F1, `document_type`) fails only when it **drops** by more than `TOLERANCE` = 0.5 pp (247); `invented` (249) and `lines.extra` (251) fail only on a **rise**. Nothing else in the file is compared. `check_usable` does not compare `prompts`, `models`, `case_count` or `mode`.
- **CI**: the `evals` job runs exactly `uv run python -m evals.run --replay --fail-on-regression` (`ci.yml:282`), on paths incl. `apps/api/evals/**` (`ci.yml:54`), and is in `ci-ok.needs` (`ci.yml:291`). The `api` job runs `uv run pytest -q` (`ci.yml:71`) on `apps/api/**` (`ci.yml:49`); `addopts` only deselects `integration` and `live` (`pyproject.toml:82`), so the full-replay test below runs there.
- **`EVALS_MAY_FAIL` / the `m1/engine` exception no longer exists**: removed in PR 9 (`ci.yml:294` comment; no `EVALS_MAY_FAIL` in `ci.yml`). `evals` must be green on this PR.
- **Nothing keys on exit codes outside the runner's own tests/docs**: `ci.yml` only uses non-zero; `evals-live.yml` never gates (Q-PR8-5); `docs/runbooks/` has no eval exit codes. Codes are pinned in `tests/evals/test_run.py:278–298` (set = {2,10,…,24,40}) and the combinatorial `test_only_a_scored_run_that_passes_returns_zero` (1173–1243, `seen == {0, *_EXIT_CODES.values()}`), documented in `evals/README.md:634–663`, `run.py:16–43`, ADR 0015 line 43.

### Reproducing `qa`'s 2 → 3 mutant (analysis from the code; T1 confirms it by running)
`test_ci_command_passes_on_the_committed_repo` (`tests/evals/test_run.py:1290–1325`) runs the real entry point, asserts exit 0 and `gate: passed`, then **loads the committed `baseline.json`** (1306) and asserts the replay's printed lines end with the baseline's `(numerator / denominator)` for header, line field, `document_type`, invented and correct-null (1307–1318), and the printed `extra lines`, `known-gap lines`, `calls` equal the baseline's (1319–1325). So it compares the **replay against `baseline.json`**, not against hard-coded numbers.

- Mutant `invented.numerator` 2 → 3: `gate()` passes (2 > 3 is false, `baseline.py:249`), so the runner exits 0 and the **`evals` job stays green**; the test then fails at label `invented values` (replay prints `(2 / 3139)`, expected `(3 / 3139)`), so the **`api` job goes red**. qa's mutant is **already caught in CI today**, only by pytest, not by the gate itself.
- What the test does **not** compare (each survives today: gate exit 0 and the test passes):

| `baseline.json` field | Why it survives |
|---|---|
| `lines.expected`, `lines.matched` | only the replay's F1 percent is printed (`report.py:83–85`); the test checks no line count but `extra` / `known_gap`; a lowered baseline F1 never regresses |
| `case_count` | the test compares stdout with `len(by_name())` (1300), not the baseline; `check_usable` ignores it |
| `failed_cases` | printed from the replay (`report.py:80`), never compared |
| `latency_ms`, `cost_usd` | printed (`report.py:98–99`), never compared |
| `prompts`, `models`, `mode` | metadata; `check_usable` ignores them |
| `created_at` | changes on every write: never compared (by design) |

- And the gate itself: a local `--fail-on-regression` run and the `evals` job pass a loosened baseline; only pytest notices. OD3 option (a) puts the check in the runner, so the gate and the test agree.

## 3. The behaviour change
- **What is compared, exactly:** the committed baseline against `baselines.from_run(run, ...)` built from the same replay (the object `--write-baseline` would write), **every field except `created_at`**: `baseline_version`, `scoring_version`, `schema_version`, `fixture_set_sha256` (already 24 earlier, so never differ here), `prompts`, `models`, `case_count`, `mode`, `header_accuracy`, `line_field_accuracy`, `document_type_accuracy`, `invented`, `correct_null` (numerator **and** denominator each), `lines.expected|matched|extra|known_gap`, `failed_cases`, `calls`, `latency_ms`, `cost_usd` (compared as `Decimal`, so `1.7387030` = `1.738703`). Built by construction from the model fields minus an explicit exclude set `{"created_at"}`, so a field added to `eval_baseline.v1` later is compared by default. Replay values are deterministic: latency and token usage come from the cassettes (`app/llm/fake.py:209–219`), cost from the code-side `PRICES` table (`app/llm/pricing.py`), models and prompts from `run.json` = the loaded prompts (checked at `run.py:437`).
- **Where:** new `baseline.differences(committed, replayed) -> list[Difference]` (`Difference(path: str, baseline: int | None, current: int | None)`; counts for integer leaves, `None` for non-count fields), flattened to dotted paths (`invented.numerator`, `lines.matched`, `prompts`, `models`). `gate()` stays as is (regression semantics, its tests unchanged).
- **Exit code:** new **`EXIT_BASELINE_STALE = 41`** (recommended, Q-BE-1), checked **after** 40: regressions → 40 with today's message unchanged; else differences → 41; else 0. So 41 always means "no regression, but `baseline.json` is not the replay's". Reusing 40 would make the prompt-change comparison (ADR 0015 note, two-step gate on shared cases: an improving new prompt vs the old comparison baseline) indistinguishable from a real regression.
- **Messages** (ASCII only, Windows console safe):
  - stderr, one line: `evals: baseline.json differs from the replay (no regression; re-write it with --replay --write-baseline): invented.numerator 3 -> 2, lines.matched 700 -> 713, prompts`. Counts for integer paths; names only for `prompts`, `models`, `mode`, version strings; `cost_usd` as its decimal string (already printed on stdout). Never a case name or value.
  - stdout gate line: `gate: FAILED: baseline differs from the replay: invented.numerator, lines.matched`.
  - report JSON `gate.differences: [{"path", "baseline", "current"}]` (additive; report files are gitignored).
- **Re-baselining (Q-PR7-11):** unchanged path. `--write-baseline` excludes `--fail-on-regression` (`run.py:372`), so it never compares; the next gated replay is 0 by construction. Consequence: a PR that changes any count (truths, code, scoring) must now commit the re-written baseline in the same PR, improvements included.
- **`--include-private`:** still usage error 2 with either baseline flag (`run.py:374`, `398`) before the replay; `from_run` (which refuses private cases, `baseline.py:141`) is therefore only reached with public cases.
- **`--live`:** never gates (`run.py:249–251`); unchanged.
- **CI on this PR:** `evals` runs (path `apps/api/evals/**`). It is green iff the committed `baseline.json` equals a replay in every field but `created_at`. The test above already proves the 5 ratios, `extra`, `known_gap`, `calls`; `prompts`/`models` match `recordings/run.json` (checked by reading both files). Not yet proven: `lines.expected`/`matched`, `case_count`, `failed_cases`, `latency_ms`, `cost_usd` (risk R1; the first CI run on the PR decides).

## 4. Tasks (one commit each, tests first)
| # | Owner | Commit | Work | Done when |
|---|---|---|---|---|
| T0 | dev | `docs: plan for fix/baseline-exact (OD3)` | `git fetch origin; git switch -c fix/baseline-exact origin/m1/engine`; carry this untracked plan over and commit it | branch at `1db64a6` + plan |
| T1 | qa | — (no commit) | Reproduce on the branch: (a) `invented.numerator` 2 → 3 in `baseline.json`, run the full-replay test → expect FAIL at `invented values` (which also proves exit 0 + `gate: passed`, asserted first); restore. (b) `lines.matched` 713 → 700 → expect PASS (survivor); restore. Results go in the PR body | outcomes recorded; `git status` clean |
| T2 | dev | `test(evals): baseline differences name every changed field (failing)` | `tests/evals/test_baseline.py`: identical → `[]`; `created_at` alone → `[]`; parametrized over every non-excluded leaf: looser, stricter, denominator changed → exactly that path with both counts; `cost_usd` `Decimal` equality; `prompts`/`models`/`mode` → name, `None` values; a guard test that the compared set = `Baseline.model_fields` minus `{"created_at"}` | tests fail (no `differences`) |
| T3 | dev | `feat(evals): baseline.differences compares a baseline with its replay` | `evals/baseline.py`: `Difference`, `differences()`, `EXCLUDED = frozenset({"created_at"})`; docstring | T2 green; `ruff`, `mypy app tools evals` clean |
| T4 | dev | `test(evals): a stale baseline fails the gated replay with 41 (failing)` | `tests/evals/test_run.py` (tmp fixtures as today): A2/A3/A4 via a written baseline edited (`invented.numerator` +1, `correct_null.numerator` -1 or +1 as valid, `invented.denominator` +1, `lines.matched` -1, `case_count`, `failed_cases`, `latency_ms`, `cost_usd`, `models.extraction`, `mode`) → 41, exact stderr line, stdout gate line; A5 precedence (baseline `invented.numerator` below the replay plus another field changed → 40, today's message); A6 write → gate 0; A7 `_DOC_MARKER` never printed; exit-code pins (278–298) incl. 41; combinatorial: new `_BASELINES` kind `"stale"` and `_passes` unchanged (`baseline == "matching"`), so 41 must be reached. `tests/evals/test_report.py`: gate line for differences; JSON `gate.differences` | tests fail |
| T5 | dev | `fix(evals): a gated replay fails when baseline.json differs from it (OD3)` | `evals/run.py`: `EXIT_BASELINE_STALE = 41`, build `from_run(...)` once (reuse for `--write-baseline`), 40 then 41; docstring exit list. `evals/report.py`: `RunInfo.differences`, gate line, JSON | T4 green; `tests/evals` green |
| T6 | dev | `docs(evals): exact baseline gate, exit 41, baseline change checklist` | `evals/README.md` (Baseline section, exit table, replay order `→ 40 → 41`, new "Changing `baseline.json`" checklist incl. the mutant); ADR 0015 new note "Exact baseline (OD3)" + Gate/Exit codes pointers, and the shared-cases comparison reads 41 as "no regression"; `.github/pull_request_template.md` one line (Q-BE-3) | docs match code |
| T7 | qa | `test(evals): ...` only if a gap is found | Hand mutants on the new code, each against `test_baseline.py` / `test_run.py`: compare `>` instead of `!=`; `created_at` not excluded; a leaf skipped (e.g. `denominator`); 41 checked before 40; `cost_usd` compared as str; message prints a prompt hash; exit 41 → 0 when only metadata differs. Plus T1's two mutants against the full branch | each killed or listed equivalent with reason |
| T8 | chief | `docs: close M1-BASELINE-EXACT` | `docs/progress.md` row → closed with evidence (commits, CI run, T1/T7 results); m1.md row 153; m1-pr15.md item 3 | after CI green on the PR |

PR → `m1/engine`, all checks green (`evals` included). Owner merges.

## 5. Files
- Change: `apps/api/evals/baseline.py`, `apps/api/evals/run.py`, `apps/api/evals/report.py`, `apps/api/evals/README.md`, `docs/decisions/0015-eval-methodology.md`, `.github/pull_request_template.md`, `docs/progress.md`, `docs/plans/m1.md`, `docs/plans/m1-pr15.md`.
- Tests: `apps/api/tests/evals/test_baseline.py`, `test_run.py`, `test_report.py`. Unchanged but must stay green: `test_replay_e2e.py` (40 message), `tests/test_ci_workflow.py` (command unchanged).
- Not touched: `baseline.json` (unless R1 fires), recordings, fixtures, prompts, `ci.yml`.

## 6. Risks
- **R1** the committed baseline differs from a replay in a field the existing test never checked (`cost_usd` after a `PRICES` change, `latency_ms`, line counts) → `evals` 41 on the first push. Then a separate `chore(evals): re-write baseline.json by replay` commit, its diff shown to the owner (Q-BE-4). That is the check working, not a bug.
- **R2** Future cost: every count change needs a re-written baseline in the same PR (improvements too). Intended by OD3.
- **R3** The ADR 0015 two-step prompt comparison: an improving prompt now ends 41 against the comparison baseline. Documented: 41 = no regression; only 40 stops it.
- **R4** Combinatorial test runtime grows by one baseline kind (5 × 2 more layouts). Watch the 60 s per-test timeout on Windows; local timeouts are inconclusive (memory note), CI decides.
- **R5** Message length: bounded by the number of fields (~25 paths).

## 7. Local verification (PowerShell, targeted only)
```powershell
cd C:\dev\po-agent\apps\api
uv run ruff check .
uv run ruff format --check .
uv run mypy app tools evals
uv run pytest tests/evals/test_baseline.py tests/evals/test_report.py -q
uv run pytest tests/evals -q
```
`tests/evals` includes the full-replay test (~3–7 min locally). Never the full `pytest`, a direct `python -m evals.run` (full evals) or SQL mutants locally. T1 mutants: `uv run pytest "tests/evals/test_run.py::test_ci_command_passes_on_the_committed_repo" -q`, then `git restore evals/baseline.json`.

## 8. Reviews
- **`sec`: not required.** No auth, RLS, storage, uploads, webhooks or prompts (CLAUDE.md triggers). The only security-relevant surface is what the runner prints; A7 and the existing `_DOC_MARKER` tests cover it, and the new message prints field names and counts already on stdout.
- **`qa`: yes, before the PR** (T1, T7).

## 9. Open questions (recommendation each)
- **Q-BE-1 Exit code.** New 41 vs reuse 40. *Recommend 41*, checked after 40 (keeps "40 = regression", and the shared-cases prompt comparison readable).
- **Q-BE-2 Scope.** Counts only vs every field but `created_at` (adds `prompts`, `models`, `mode`, `case_count`, `latency_ms`, `cost_usd`). *Recommend every field but `created_at`*: the baseline must equal what `--write-baseline` writes; all are deterministic in replay.
- **Q-BE-3 Where the "eval PR checklist" lives.** None exists today (only `.github/pull_request_template.md` and the `sec` agent checklist). *Recommend* a "Changing `baseline.json`" checklist in `evals/README.md` (written by `--replay --write-baseline` never by hand; gated replay exits 0; the 2 → 3 and `lines.matched` mutants exit 41) plus one PR-template line: "Eval baseline changed: written by `--replay --write-baseline`, `evals` green (N/A otherwise)".
- **Q-BE-4 If R1 fires.** *Recommend* re-write `baseline.json` by replay in this PR (own commit, diff in the PR body; one local `--replay --write-baseline` run by the owner, or the dev with the owner's go-ahead, since the local rule forbids full evals for agents).
- **Q-BE-5 The full-replay test's count asserts.** Now redundant with the gate. *Recommend keep* (zero extra cost, second line of defence; comment updated).

**Owner answers (2026-12-17):** all five as recommended; Q-BE-4 with the condition in the Status line above.

## 10. Follow-on: sync PR `dev → m1/engine` (OD17)
**What it brings** (checked 2026-12-17): `git log origin/m1/engine..origin/dev` = only #37 `7f7469e`; `git diff --stat origin/m1/engine...origin/dev` = `.github/pull_request_template.md` (+1), `.github/workflows/evals-live.yml` (+116), `apps/api/tests/test_ci_workflow.py` (+307). All three already exist on `m1/engine` (from #36), so expect add/add or content conflicts in each.

**Steps** (devops; owner merges):
1. `git fetch origin; git log --oneline origin/m1/engine..origin/dev; git diff --stat origin/m1/engine...origin/dev` — paste both in the PR body.
2. `git switch -c chore/sync-dev-into-m1-engine origin/m1/engine` (after `fix/baseline-exact` merged); `git merge --no-ff origin/dev` (merge, never rebase).
3. Resolve conflicts; local checks for touched areas only (`test_ci_workflow.py`, `tests/evals` if workflows changed).
4. `git push origin chore/sync-dev-into-m1-engine`; PR → `m1/engine`, title `chore: sync dev into m1/engine (OD17)`; all checks green (the workflow path triggers `evals`, which must exit 0 under the exact gate).
5. Owner merges with **"Create a merge commit"** (never squash; if the repo allows only squash, the owner enables merge commits for this one PR).

**Conflict risk:** `.github/workflows/evals-live.yml` already exists on `m1/engine` (#36 `f670156`), so #37 may conflict (add/add or content): keep the `m1/engine` version if it is a superset, verified by diff, and say so in the PR body. `ci.yml` and `docs/progress.md` may also conflict if `dev` touched them after `m1/engine` branched.
