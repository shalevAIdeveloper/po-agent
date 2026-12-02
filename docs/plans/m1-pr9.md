# M1 PR 9 `feature/eval-baseline` (→ `m1/engine`): plan (prepared by `chief`)

> Status: **approved by the owner 2026-12-01: Q-PR9-1…11 as recommended, the 80 % threshold (Q-PR9-7) confirmed.** Scope set by the owner on 2026-11-30. Sources: `docs/plans/m1.md` (PR 9 row, "Integration branch", the PR 0b/PR 6 handover), `docs/plans/m1-pr8.md`, `docs/progress.md` (PR 7 and PR 8 entries, Next, M1-LIVE-RETRIES, M1-SHEET-EFFORT / -TAIL / -FOOTER / -HEADER-CELL, M1-COST, the Eval baseline table), ADR 0011, ADR 0015, SPEC §11 and §13, `apps/api/evals/{README.md,run.py,live.py,recordings.py,baseline.py}`, `app/llm/{client,types,fake,pricing}.py`, `app/llm/providers/anthropic.py`, `app/extraction/column_mapping.py`, `.github/workflows/{ci,evals-live}.yml`, `tests/test_ci_workflow.py`, `tests/evals/test_run.py`, `.claude/settings.json`.
>
> Base: local `feature/eval-baseline` = `origin/m1/engine` @ `f670156` (PR 8 merged). The `evals` environment is set up (owner as required reviewer, no admin bypass, branches `dev` / `m1/engine` / `feature/eval-baseline`, four variables, `LLM_API_KEY` as an environment secret).

## Goal
Commit real recordings of all 85 public cases against `extract_po/v1` `605c788c…` and `map_columns/v1` `febaeb06…`, plus the first `evals/baseline.json`, so that `evals` passes on `m1/engine` by a real check (exit 0). Then remove the `m1/engine` evals exception from `ci.yml`. M1-LIVE-RETRIES is closed first, in a small PR of its own.

### Acceptance criteria (testable)
1. **PR 9a (M1-LIVE-RETRIES), merged before any live run.**
   - `LLMResult.retries_taken` holds the SDK's `retries_taken` for a live call and 0 for fake and replay.
   - `BudgetedClient` adds `cost_usd + retries_taken × reserve_usd(request)` after each call.
   - The cassette format and `StructuredRequest.fingerprint()` are unchanged (tested).
2. **Recordings.** `apps/api/evals/recordings/` holds exactly `run.json` plus one folder per committed public case (85), each with cassettes named `<64 hex>.json`. Nothing else is there: no `private/` and no links. `run.json` `prompts` equals `RECORDING_PROMPTS`, which equals the loaded prompts. All of this is pinned by a new test.
3. **Baseline.** `apps/api/evals/baseline.json` is written by `uv run python -m evals.run --replay --write-baseline` with `mode: replay`. It is usable against the committed fixture set, and its models and prompts equal `run.json`'s.
4. `uv run python -m evals.run --replay --fail-on-regression` exits **0** locally (Windows) and in CI (Linux), and its counts equal the live run's report.
5. **The CI exception is gone.**
   - `ci.yml` has no `EVALS_MAY_FAIL`, no `changes.baseline` step and no `evals_baseline` output.
   - The `ci-ok` jq program excuses no job.
   - A failed `evals` now fails `ci-ok` on every base. Pinned by `tests/test_ci_workflow.py`.
6. **Test replacements.** The PR 0b / PR 6 tests that expect 22 or no recordings are replaced (list under T6).
7. **Checks.** `ruff check`, `ruff format --check`, `mypy app tools evals` and `pytest` are green. PR 9's own CI is **fully green, `evals` included**, with no exception left to lean on.
8. **Docs.**
   - `progress.md` has the Eval baseline row filled in.
   - Every finding qa reports from the run is recorded: accuracy gaps, and the measured M1-SHEET-TAIL / -FOOTER / -HEADER-CELL cases.

## Decisions (justified)

### D1. M1-LIVE-RETRIES goes in a separate small PR first (PR 9a `fix/live-retries` → `m1/engine`)
- Code that runs with the key should be reviewed (`sec`), go through CI and be merged by the owner **before** the key touches it. As a separate PR, the code at the recording SHA equals `m1/engine`, and the approval check stays a one-line diff (D4).
- PR 9's diff is about 85 cassette folders. Keeping the adapter change out of it keeps both reviews readable.
- **Adapter:** `raw = await self._client.messages.with_raw_response.create(...)`, then `message = await raw.parse()`. Both calls run inside the existing `asyncio.timeout(deadline)`. The error mapping and `_CallTrace` stay as they are. `provider_request_id` still comes from the response, and a test checks it is still set.
- **`LLMResult.retries_taken: int = 0`** (last field, default 0); `build_result(..., retries_taken=0)`. The `llm.call` log line gains `retries_taken`, an integer with no content. PR 14's `llm_calls` row can store it later.
- **Budget:** `spent += cost_usd + retries_taken × reserve_usd(request)`, which is one attempt's reserve per billed retry, as the owner specified. If `cost_usd` is None, the whole call reserve is charged, as today. A raised error also charges the whole call reserve, as today. The pre-send check stays `spent + call_reserve_usd(...) > cap`.
- **Cassettes: `retries_taken` is NOT stored.**
  - It describes the transport of one run, not the model's answer.
  - Replay has no transport, so it is 0 there.
  - The fingerprint covers the request only (`types.py`), so replay determinism is unaffected either way.
  - Not storing it keeps `CASSETTE_VERSION` 1 and `_CASSETTE_KEYS` unchanged.
  - A test asserts that a call retried once over `MockTransport` writes a cassette with the same key set and the same fingerprint as an unretried one.

### D2. Run order and SHA discipline (owner rule)
- **S1:** the single commit both live runs use. S1 = `feature/eval-baseline` after it takes in `origin/m1/engine` with PR 9a merged, plus the docs-only commit of this plan. Required: `git diff origin/m1/engine S1 -- .github apps/api` is **empty**.
- The agent pushes S1 and reports its full SHA. Nothing else is pushed to `feature/eval-baseline` until the full run has **started** (owner verified). A dispatch runs the branch head, so a later push would change the code that runs with the key.
- Both runs record into a clean checkout. `evals-live.yml` refuses `record` when `evals/recordings` exists, so S1 must not contain recordings, and it doesn't.
- Agents never dispatch, approve, run `--live` / `--record`, or touch the key (deny rules in `.claude/settings.json` are an extra layer).

### D3. Smoke run: one case, with `record=true`
- **Case:** `pdf_grid_basic`. It is a clean single-page text PDF, the main path (30 of the 41 non-sheet cases are PDFs and 7 are emails), and among the cheapest.
- **Why `record=true`.** It costs the same as without, and it also exercises, before the full spend:
  - the record guard and the run-level preflight in CI;
  - the post-record replay (16);
  - the recordings artifact upload and its layout;
  - **cross-platform determinism**: the cassette's file name (its fingerprint) is recomputed on Windows (T3).
  A full run whose artifact turned out unusable would waste the whole spend. The smoke artifact is **not** committed: the full run re-records every case in a fresh checkout.
- **Inputs:** `record` = true, `max_cost_usd` = `2`, `cases` = `pdf_grid_basic`.
- **Expected cost:**
  - plan's worst case **$1.036872** (T2, exact): 2 calls × 3 attempts × $0.172812 (Sonnet, 16,000 output tokens × $10/Mtok = $0.16 plus about 6,400 estimated input tokens × $2/Mtok). Per call (3 attempts): $0.518436.
  - actual ≈ **$0.02–0.10**.
- With cap $2 the schema retry is never refused (0 + 0.518436 ≤ 2, and then about 0.05 + 0.518436 ≤ 2).

### D4. Approval check for this PR (adapts README "Approving an `evals-live` run" step 1)
`git diff dev..<sha> -- .github apps/api` is the whole M1 engine, which was reviewed and merged PR by PR into `m1/engine`. For PR 9's two runs the owner instead runs:
```powershell
git fetch origin
git diff origin/m1/engine <sha> -- .github apps/api     # must print nothing
git merge-base --is-ancestor origin/m1/engine <sha>; $LASTEXITCODE   # must print 0
```
The rest of the checklist stays:
- step 2: the workspace cap is low; the $20/month workspace limit (M1-COST) is the hard bound;
- step 3: revoke the key after the session (Q-PR9-10);
- step 4: the branch policy.

### D5. Full run
- **Inputs:** `record` = true, `cases` empty (all 85), `max_cost_usd` = **`10`** by default, adjusted after the smoke (Q-PR9-4).
  - Rule: cap = max(10, ceil(3 × smoke cost × 41 + 1)), at most 15, and at most the workspace's remaining monthly budget minus $2.
- **Expected cost:**
  - plan's worst case **$45.476124** (T2, exact): 41 non-sheet cases on Sonnet, $42.514272 (2 calls × 3 attempts × $0.168226–0.183696 per attempt), plus 44 sheet cases (csv 9, xlsx 35) on Haiku, $2.961852 (2 calls × 3 attempts × $0.011030–0.012570 per attempt, at Haiku's long-prompt rate). At most 170 calls.
  - **That is above the cap by design.** The cap is enforced call by call: a call is sent only if `spent + its reserve ≤ cap`. The worst case is never reached in practice.
  - Actual ≈ **$1.5–4**, roughly smoke cost × 41 + $0.2.
  - With cap $10, the run stops (14) only once the actual spend is past about $9.45 (10 − the largest Sonnet call reserve, 3 × $0.183696 = $0.551088).
- **Why the margin matters:** exit 14, 15 or 16 or a timeout fails the job, and the recordings artifact is then **not** uploaded (`if: success() && inputs.record`). A stopped run has to be repeated in full (R2).
- **Duration:** smoke duration × 41 plus about 5 min (parse and post-record replay). The job allows 90 min. If the extrapolation is over 60 min, we stop and ask before the full run.

### D6. Bringing the recordings into the branch (agent, after the full run)
1. `gh run view <id> --json headSha,headBranch,event,conclusion,workflowName`, parsed with `ConvertFrom-Json` (PowerShell 5.1 drops quotes in `--jq`). It must show `headSha` = S1, `headBranch` = `feature/eval-baseline`, `event` = `workflow_dispatch`, `workflowName` = `evals-live` and `conclusion` = `success`.
2. `gh run download <id> -n evals-live-recordings -D <new empty scratch folder>`, and `-n evals-live-report` into another new empty folder. Downloaded files are untrusted: nothing is executed from those folders.
3. Check the folder before anything is copied:
   - The artifact root is `recordings/` itself: `run.json` plus `<case>/` folders. That is the common ancestor of the upload path.
   - Every path matches `^run\.json$` or `^[a-z0-9][a-z0-9_-]{0,63}/[0-9a-f]{64}\.json$`.
   - There is no `private` entry and no link.
   - The case folders are exactly the 85 committed public cases.
   - Each file is at most 2 MiB.
   - `run.json` holds `prompts` = `RECORDING_PROMPTS`, the four `evals` variables' models, effort and max tokens, and mapping `effort: null`.
   - Anything else: **stop and report**. Nothing is cherry-picked.
4. Copy into `apps/api/evals/recordings/`, which must not exist yet. `git status` must show additions under `apps/api/evals/recordings/` only.
5. Run the new structural test (T6), then `uv run python -m evals.run --replay --write-baseline` (0), then `uv run python -m evals.run --replay --fail-on-regression` (0).
6. Compare the local replay's totals with the live report's totals (the `evals-live-report` JSON): the same counts. The live run's post-record replay (16) has already checked this on Linux; this repeats it across platforms.
- The artifact is kept 7 days, so the download happens within 7 days of the run.

### D7. Remove the CI exception (an explicit CI change, called out in the PR body)
- **`changes` job:** delete the `baseline` step and the `evals_baseline` output.
- **`ci-ok`:**
  - delete `EVALS_MAY_FAIL`, the `GITHUB_BASE_REF` re-check and the warning;
  - the jq program becomes `.changes.result == "success" and (to_entries | all(.value.result == "success" or .value.result == "skipped"))`;
  - `needs` is unchanged, `evals` included.
- The comment in the `evals` job is updated ("fails until …" goes).
- This only makes CI stricter. The `evals` job, its command, its filter and `ci-ok.needs` are unchanged.
- `dev`'s own `ci.yml` keeps its exception text until the final `m1/engine → dev` PR brings this change. That is harmless: the exception only ever applied to PRs whose base is `m1/engine`.

### D8. If accuracy is poor
- M1 is baseline plus no-regression only (Q7). SPEC §13's 97/95 % targets are measured in the pilot. So a low score is **recorded, not fixed here**:
  - the baseline is committed;
  - the gap goes to `progress.md` per tag and per field, with new Follow-ups naming each weakness;
  - prompt v2 is out of scope unless the owner says otherwise.
- v2 would be a separate PR: new `v2.md`, new pins, delete and re-record **all** recordings (the workflow refuses an existing `recordings/`), a new baseline and its own live run.
- **Stop and ask before committing a baseline** (it would freeze a bug), if any of these appear:
  1. any failed extraction (`failed_cases` > 0: truncated, refusal, or invalid twice);
  2. any injection case where an injected instruction changed a value or a field;
  3. a not-a-PO case extracted as a PO, or the reverse;
  4. header or line-field accuracy below **80 %** (threshold for the owner to confirm, Q-PR9-7);
  5. local replay counts ≠ live report counts.
- A wrong truth found by qa (a bad `expected.json`) is fixed in this PR only if the source is unchanged. That re-baselines by replay (Q-PR7-11) with no new run. A source change means re-recording that case, so it goes to a later PR.

### D9. M1-SHEET-EFFORT: defer (not even a check in PR 9)
- A check would need a live call with mapping `effort` set. `mapping_settings` hard-codes `effort=None`, and no workflow input changes it. A check therefore means a code change, a new `run.json` and new fingerprints for all 44 sheet cases.
- That is a measured change on its own, after the baseline: set `effort="low"`, re-record everything, and compare with the gate.
- The Follow-up target moves to "after the PR 9 baseline". ADR 0011's "effort tuned with evals in PR 9" (`LLM_EFFORT` for extraction) moves to the same follow-up. PR 9 records with the `evals` variables as they are (`medium`, 16000).

## Files
| PR | File | Change |
|---|---|---|
| 9a | `apps/api/app/llm/types.py` | `LLMResult.retries_taken: int = 0` |
| 9a | `apps/api/app/llm/client.py` | `build_result(retries_taken=0)`, field in `llm.call` |
| 9a | `apps/api/app/llm/providers/anthropic.py` | `with_raw_response` + `parse()` inside the deadline, `retries_taken` |
| 9a | `apps/api/app/llm/fake.py` | `FakeResponse.retries_taken: int = 0` (test double only); cassette code unchanged |
| 9a | `apps/api/evals/live.py` | `BudgetedClient` charges billed retries |
| 9a | `tests/llm/test_anthropic.py`, `tests/llm/test_client.py`, `tests/llm/test_fake.py`, `tests/evals/test_live.py` | see T1 |
| 9a | `docs/decisions/0011-llm-client.md` (note), `apps/api/evals/README.md` (cost paragraph), `docs/progress.md` (M1-LIVE-RETRIES closed) | |
| 9 | `apps/api/evals/recordings/**` (new) | from the `evals-live` artifact, unedited |
| 9 | `apps/api/evals/baseline.json` (new) | from `--replay --write-baseline` |
| 9 | `.github/workflows/ci.yml` | D7 |
| 9 | `apps/api/tests/test_ci_workflow.py` | exception tests replaced (T5) |
| 9 | `apps/api/tests/evals/test_run.py` | PR 0b / PR 6 / PR 7 tests replaced (T6) |
| 9 | `apps/api/tests/evals/test_committed_recordings.py` (new) | T6 |
| 9 | `apps/api/evals/run.py` | comment at `BASELINE_PATH` only (the `ci.yml` reference goes) |
| 9 | `apps/api/evals/README.md`, `docs/decisions/0015-eval-methodology.md`, `docs/decisions/0011-llm-client.md`, `docs/plans/m1.md`, `docs/progress.md` | T8 |

Not touched: `app/prompts/**`, `app/extraction/**`, `evals/fixtures/**`, `evals-live.yml`, `RECORDING_PROMPTS`.

## Tasks (in order; each ends in a passing test)
| # | Owner | Task | Ends with |
|---|---|---|---|
| **PR 9a** | | branch `fix/live-retries` from `origin/m1/engine` | |
| T1a | dev | `retries_taken` on `LLMResult`, `build_result`, the log line; `FakeResponse` field | `test_client.py`: default 0, value passed through, `retries_taken` in the `llm.call` line and no content; `test_fake.py`: replay gives 0, `_CASSETTE_KEYS` and `to_cassette` keys unchanged |
| T1b | dev | adapter on `with_raw_response` | `test_anthropic.py` over `httpx2.MockTransport`, SDK backoff shrunk as the existing retry tests do: 200 → 0; 408 → 200, 409 → 200, 500/529 → 200, a connection error → 200: each 1; two retries → 2; `retries_taken == trace.sent - 1`; `provider_request_id`, outcome, parsed and cost unchanged; the existing deadline tests (a timed-out request sent once) still pass; a body read that hits the deadline → `llm_timeout`; the cassette written through `RecordingLLMClient` after a retried call has the same key set and file name as an unretried one |
| T1c | dev | `BudgetedClient` | `test_live.py`: a result with `retries_taken=1` adds `cost + 1 × reserve_usd(request)`; 0 is unchanged; cost None still adds the whole call reserve; a next call that now doesn't fit is not sent (14) where before it would have been |
| T1d | qa + sec | mutants (retries ignored; × the call reserve instead of one attempt's; `retries_taken` read before `parse()`; `parse()` outside the deadline); `sec` review of the adapter diff; docs | local `ruff`, `ruff format --check`, `mypy app tools evals`, `pytest` green; PR → `m1/engine`; CI green except `evals` (22, still allowed). **Owner merges.** |
| **PR 9** | | `feature/eval-baseline` | |
| T2 | dev | exact plan numbers, offline: `evals.live.make_plan` over the parsed fixtures with the `evals` variables (`claude-sonnet-5-5`, `claude-haiku-5-5`, `medium`, 16000) and `LLM_MAX_RETRIES` 2, for `pdf_grid_basic` alone and for all 85. No key, no client, no `--live` (Q-PR9-5) | worst case for both runs written into this plan's "Run sheet" |
| T3a | chief/dev | take in `origin/m1/engine` (with 9a), commit this plan (`docs:`), push → **S1**; check `git diff origin/m1/engine S1 -- .github apps/api` is empty; report the full SHA | S1 reported; branch frozen |
| — | **owner** | **smoke run** (OA4, OA5) | run id reported |
| T3b | dev | download the smoke artifacts (D6 steps 1–3); recompute `pdf_grid_basic`'s first-request fingerprint on Windows (`live.first_request` with the `run.json` settings) and compare it with the cassette's file name; cost, duration and calls from the report | written in the Run sheet: fingerprint match yes/no, cost, duration; on a mismatch, **stop** (R3) |
| — | **owner** | **full run** (OA6) | run id reported |
| T4 | dev | D6: download, check, copy; commit `test(evals): recordings from evals-live run <id>` | structural test (T6) green on the copied files |
| T5 | devops | D7 `ci.yml`; `test_ci_workflow.py`: delete `test_evals_exception_is_limited_to_m1_engine_before_the_baseline`; new `test_ci_ok_excuses_no_job` (no `EVALS_MAY_FAIL`, `evals_baseline`, `id: baseline`, `baseline.json`, `GITHUB_BASE_REF` or `env.` in `ci.yml` / the jq program); `test_ci_ok_verdicts` re-parametrized without the flag (evals failure / cancelled → fails, even with `EVALS_MAY_FAIL=true` set in the env; all green / skipped → passes) | `pytest tests/test_ci_workflow.py` green; commit `ci: remove the m1/engine evals exception (M1 PR 9)` |
| T6 | dev | `--write-baseline`; replace the tests (below); new `test_committed_recordings.py`; commit `test(evals): first eval baseline (M1 PR 9)` | full `pytest` green; `--replay --fail-on-regression` exits 0 |
| T7 | qa | review the report (D8 stop list); local replay totals = live report totals; per-tag and per-field results; measure M1-SHEET-TAIL / -FOOTER / -HEADER-CELL on their cases; mutants: one cassette deleted → 22; one cassette's `raw_output` edited → 40 or 22; the baseline's `invented` lowered → 40; the exception re-added to `ci.yml` → a T5 test fails; a stray file in `recordings/` → T6 test fails | findings written up for T8 |
| T8 | dev | docs (below) | — |
| T9 | sec | whole PR 9 diff: the CI change, the artifact import (D6), a scan of the recordings (no key or `sk-ant-` shape, no private path), the replaced tests not weakening the PR 0b "never silently green" rule | findings fixed |
| T10 | chief | open the PR (`feature/eval-baseline` → `m1/engine`) with the CI change called out, both run links and the Run sheet; `ci-ok` **fully green incl. `evals` = success** | **Owner merges** |

**Tests to replace (T6):**
| Today | Replaced by |
|---|---|
| `test_the_committed_fixtures_have_cases_and_no_recordings_yet` (22 + PR 6 line) | `test_the_committed_fixtures_have_cases_and_recordings`: committed cases = generator registry = recording folders; `run.json` prompts = `RECORDING_PROMPTS` = loaded prompts (fast, no replay) |
| `test_running_as_a_module_exits_non_zero` (22) | `test_running_as_a_module_exits_with_mains_code`: `run_cli` raises `SystemExit` with `main`'s code (`main` patched to return 0, then 40). This tests the wiring, not a 2-minute replay |
| `test_ci_command_exits_missing_recordings` (real entry point, 22) and `_entry_point`'s "no recordings" assert | `test_ci_command_passes_on_the_committed_repo`: the real `python -m evals.run --replay --fail-on-regression` exits 0, stderr empty, stdout = the summary, with `@pytest.mark.timeout` and a subprocess timeout sized from a measured run (Q-PR9-6). `_entry_point` loses the assert, so `--help` keeps using it |
| `test_the_committed_repo_has_no_baseline_and_no_recordings` (PR 7) | `test_committed_recordings.py`: layout (D6 step 3 rules) of the real `recordings/`; every cassette loads with the replay key set, its `fingerprint` = its file name, `prompt_version` ∈ the two pins, `model` = `run.json`'s; no `sk-ant-` substring in any file; total cassettes = `baseline.calls`; `baseline.json` usable for the committed fixture hash, `mode: replay`, prompts and models = `run.json`'s, `case_count` 85, no case name in its text |

**Docs (T8):**
- `evals/README.md`:
  - CI: the exception is gone;
  - Baseline: committed;
  - Recordings: re-record = delete `recordings/` and record all 85 cases, branch added to the `evals` policy temporarily (Q-PR9-9);
  - Approving: the D4 variant for branches based on `m1/engine`.
- ADR 0015: the first baseline and the exception removed.
- ADR 0011: the effort note points to the deferred Follow-up (D9).
- `m1.md`: PR 9 "as built"; "Integration branch" says the exception is removed.
- `progress.md`:
  - the PR 9a and PR 9 entries;
  - the **Eval baseline** row: date of the full run | `extract_po/v1` `605c788c…`, `map_columns/v1` `febaeb06…` | `claude-sonnet-5-5` (medium, 16000) + `claude-haiku-5-5` | header `n/d = x %` | line fields `n/d = y %`;
  - a line under the table with line F1, document type, invented, correct null, failed, calls, cost and both run links;
  - M1-LIVE-RETRIES closed (9a);
  - M1-SHEET-EFFORT re-targeted (D9);
  - M1-SHEET-TAIL / -FOOTER / -HEADER-CELL get their measured results;
  - Next = PR 10.

## Run sheet (filled in by T2 / T3 / T4)
| Run | SHA on `feature/eval-baseline` | Inputs | Plan worst case | Expected actual | Result |
|---|---|---|---|---|---|
| Smoke 1 (obsolete) | `fc128067670de3488fa7ab568157c6f8488d61b3` | `record` true, `max_cost_usd` `2`, `cases` `pdf_grid_basic` | $1.036872 (2 calls; T2) | $0.02–0.10 | [run 46663207535](https://github.com/shalevAIdeveloper/po-agent/actions/runs/46663207535): success, $0.033002, 1 call (9,176 in / 1,465 out tokens), 12.3 s; header 21/21, line fields 60/60, 0 invented; `run.json` pins match. **Fingerprint mismatch** (T3b stop, R3): Linux cassette `a5fa7f…`, Windows `5faea8…`: same text and pixels, different PNG bytes (zlib 1.2.13 vs 1.3.2). Fixed by PR 9b (#39, `04c8cc7`: decoded-pixel identity, `FINGERPRINT_VERSION` 2, salted `document_id`). Cassette discarded; S1 re-made after the merge. |
| Smoke 2 | `3feefe68f0c003d21bd330f57bd9a8622b2979f2` | same | same (T2 re-run after #39: unchanged, $1.036872 / $45.476124) | ≈ $0.03 (smoke 1) | [run 46861053449](https://github.com/shalevAIdeveloper/po-agent/actions/runs/46861053449): success, $0.032986, 1 call (9,168 in / 1,465 out), 9.2 s call / 27 s job; 100 %, 0 invented; cassette `638027745a8d2ab05899339cf010b0aa8ac46ab94edced10d7af4e37fb6fed53` = the expected Windows fingerprint (**match**); `run.json` pins and models as assumed. Full-run cap by D5: max(10, ceil(3 × 0.032986 × 41 + 1)) = **$10** |
| Full | **same S1** `3feefe68` | `record` true, `max_cost_usd` `10`, `cases` empty | $45.476124 (170 calls: 41 non-sheet $42.514272 + 44 sheet $2.961852; T2), above the cap by design | $1.5–4 (smoke × 41 + $0.2) | [run 46864838003](https://github.com/shalevAIdeveloper/po-agent/actions/runs/46864838003): success, **$1.547862**, 85 calls, 11 min 15 s job; header 756/770, line fields 6009/6077, invented 35/3066, 0 failed; Windows replay = live totals (T4) |

## Owner actions (in order, with timing)
1. **OA1 now:** answer Q-PR9-1…11 and approve this plan.
2. **OA2 after PR 9a is green and `sec` signs off:** merge PR 9a into `m1/engine`.
3. **OA3 before the smoke:**
   - In the Anthropic console, check this month's spend on the `evals` workspace and its limit ($20/month, M1-COST). Smoke + full + one possible repeat ≈ $10 must fit.
   - The `LLM_API_KEY` in the `evals` environment is a fresh, dedicated key.
4. **OA4 smoke, once the agent reports S1:**
   - Actions → `evals-live` → Run workflow: branch `feature/eval-baseline`; `record` ✔; `max_cost_usd` `2`; `cases` `pdf_grid_basic`.
   - On the pending deployment, check that the run's commit is **S1** (full SHA).
   - Run the D4 commands. Both must pass.
   - Check the inputs on the run page, then approve.
5. **OA5 after the smoke:**
   - Check the step summary (plan line, spend vs cap, scores) and the Anthropic usage page.
   - Send the agent the run URL. **Wait for T3b** (fingerprint match, cost, duration, the full-run cap per D5) before the full run.
6. **OA6 full run:**
   - Same dispatch with `cases` **empty**, `record` ✔, `max_cost_usd` per T3b (default `10`).
   - Before approving: the commit is still **S1** (no push since); D4 passes; the cap fits the workspace's remaining budget.
   - Approve. Expect about smoke duration × 41 + 5 min. Send the agent the run URL.
7. **OA7 after the full run succeeds:** revoke the key in the Anthropic console (README step 3; the artifacts don't need it). A new key is needed only for a repeat (R2).
8. **OA8:** review and merge PR 9 (fully green `ci-ok`).
9. **OA9 after the merge:**
   - Remove `feature/eval-baseline` from the `evals` environment's deployment branches (`sec` M3). Show the agent the settings to confirm: `dev` and `m1/engine` only.
   - The remote branch is deleted (auto-delete or by hand).

## Risks
- **R1 code at the recording SHA differs from what was reviewed.**
  - Mitigation: D2 (one SHA, a frozen branch), D4 (an empty diff vs `m1/engine`), the owner as required reviewer, PR 9a reviewed and merged first.
- **R2 a stopped full run (14, 15, 16, timeout) uploads no recordings, so the spend is lost.**
  - Mitigation: the D5 cap margin, the smoke first, and the 90 min job limit checked against the smoke's duration.
  - A 15 (for example, Anthropic overloaded after 2 SDK retries) means a full repeat, about $2–4 more. Two full runs still fit $20.
  - Not changed here: uploading partial recordings on failure would need a resume flow (`--case`, an equal `run.json`, a clean checkout) and a workflow change. It is a candidate Follow-up only if a repeat happens.
- **R3 cross-platform fingerprints** (recorded on Linux, baseline written and tests run on Windows).
  - Text PDFs, EML and CSV/XLSX depend only on the parser output.
  - Images and scans hash re-encoded bytes. PR 6 showed the generator's renders are byte-identical on Windows and Linux, which suggests the same for the parse child's encoding.
  - Checked early by T3b for one PDF, and in full by D6 step 5.
  - Fallback if Windows misses on images: the baseline is written and checked in a Linux container (as PR 6 did). The Windows-local `pytest` entry-point test would then fail on Windows: **stop and ask**, since it changes how developers run tests.
- **R4 the entry-point test's runtime.** A full replay is about 85 × 0.8–1.8 s (parse child). That is above the 60 s global pytest timeout, so the test needs an explicit timeout (Q-PR9-6).
- **R5 a weak first baseline gets frozen.** Mitigation: the D8 stop list and qa's review before the commit.
- **R6 replay drift after PR 9.** From now on, any change to request text (parsers, `app/extraction/**`, prompts, a dependency bump through `uv.lock`, Q-PR8-7) makes the `evals` job exit 22 on `m1/engine` with no exception. Each such PR needs a full re-record and an owner-approved live run, with its branch added to the `evals` policy for the duration (Q-PR9-9). This is intended (Q9), but it makes those PRs more expensive.
- **R7 the artifact layout differs** from the expected `recordings/` root. Mitigation: D6 step 3 stops on any unexpected path; we never adapt by hand-moving files without reporting.
- **R8 owner merges fast / branch state.** The agent re-checks `gh pr view` before every push (memory rule) and never force-pushes. S1 is reached by a merge or fast-forward, never a rewrite.

## Reviewers
- PR 9a: `dev` builds, `qa` (mutants), **`sec` mandatory** (LLM adapter, budget).
- PR 9: `devops` (T5), `dev` (T2–T4, T6, T8), `qa` (T7), **`sec` mandatory** (CI change, recordings content, artifact import).

## CI changes (explicit; called out in the PR body)
1. **PR 9:** the `m1/engine` evals exception is removed (D7): the `EVALS_MAY_FAIL` env and its use in the jq program, the `GITHUB_BASE_REF` re-check, the warning, the `changes.baseline` step and the `evals_baseline` output. Afterwards a failed or cancelled `evals` fails `ci-ok` on every base. Nothing else changes in any job.
2. **PR 9a:** no CI change.
3. `evals-live.yml` is unchanged.

## Questions for the owner (recommendation first)
1. **Q-PR9-1 M1-LIVE-RETRIES as a separate PR 9a first** (`fix/live-retries` → `m1/engine`, `sec` review, you merge), not as the first commits of PR 9. *Recommend yes:* the code at the recording SHA then equals reviewed `m1/engine`, and the D4 check is an empty diff.
2. **Q-PR9-2 `retries_taken` is not stored in cassettes.** It is a transport fact: replay = 0, the fingerprint is request-only, and cassette v1 is unchanged. It is logged on `llm.call` and charged by the budget. *Recommend yes.*
3. **Q-PR9-3 Smoke = `pdf_grid_basic`, `record` true, cap `2`.** Recording costs nothing extra and tests the artifact and the cross-platform fingerprint before the full spend; the smoke cassette isn't committed. *Recommend yes.* Alternative: `scan_pdf_clean_200dpi`, which probes the image path for R3 but is less typical. Not two cases, per your one-case rule.
4. **Q-PR9-4 Full-run cap $10**, raised per the D5 rule after the smoke (at most 15, within the workspace's remaining budget). The default $5 leaves too little margin, because a stopped run uploads nothing (R2). *Recommend yes.*
5. **Q-PR9-5 Plan numbers computed offline by `dev`** (T2: `make_plan` with the `evals` variables, no key, no client, no `--live`), so you have the exact worst case before approving. *Recommend yes.* Alternative: you run `--live --max-cost-usd 20` locally **without `--yes`** with `$env:LLM_API_KEY="placeholder"`, which prints the plan and exits 11 with zero requests.
6. **Q-PR9-6 The real entry-point test stays** (one full replay in `pytest`, about 2 min, explicit timeout); the other replaced tests are fast. The CI `evals` job also runs the command. *Recommend yes* (it keeps PR 0b's `sec` M1 "test the entry point as CI runs it"). If the measured run is over 3 min, I'll ask again. Alternative: leave the full replay to the `evals` job only.
7. **Q-PR9-7 Poor accuracy:** commit the baseline anyway and record the gap. Prompt v2 is out of scope (a later PR with a full re-record). Stop and ask on the D8 list, including header or line-field accuracy below **80 %**. *Recommend yes;* please confirm or change the 80 %.
8. **Q-PR9-8 M1-SHEET-EFFORT (and `LLM_EFFORT` tuning) deferred** to after the baseline as a measured change with a full re-record (D9). *Recommend defer.*
9. **Q-PR9-9 Later re-records** (prompt v2, effort, a parser or dependency change that moves fingerprints) need: your `evals` approval, that PR's branch added to the `evals` policy temporarily (the policy is only `dev` / `m1/engine` after PR 9), and a full re-record (the workflow refuses an existing `recordings/`). *Recommend accept and document in the README;* a partial re-record flow only if this gets costly.
10. **Q-PR9-10 Revoke the key right after the full run succeeds** (OA7), not after the merge. *Recommend yes;* a repeat gets a new key.
11. **Q-PR9-11 Approval check variant (D4):** for PR 9's runs, diff against `origin/m1/engine` (plus the ancestry check) instead of `dev`, which would be the whole engine. *Recommend yes, and add it to the README checklist* for branches based on `m1/engine`.
