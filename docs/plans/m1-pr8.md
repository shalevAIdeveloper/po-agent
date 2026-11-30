# M1 PR 8 `feature/evals-ci` (→ `m1/engine`): plan (prepared by `chief`)

> Status: **approved by the owner 2026-11-29**: all ten recommendations (Q-PR8-1…10) accepted. Checked the same day with `gh repo view`: the default branch is **`dev`** (so Q-PR8-1's PR targets `dev`), and the repo is **public**, so "Required reviewers" is available for the `evals` environment (Q-PR8-2: the owner adds themself; the alternative guards stay as extra layers). Public repo consequence: `evals-live` artifacts and the step summary are readable by any signed-in GitHub user; acceptable because both hold synthetic public cases only (counts in the summary, synthetic values in the report, cassettes that PR 9 commits anyway). Scope set by the owner 2026-11-29. Sources: `docs/plans/m1.md` (PR 8 row and details, §2 test doubles, §6 "How it runs", Q9, "Integration branch", PR 7 "as built"); `docs/plans/m1-pr7.md` (D2 "Live", M1-REC, Q-PR7-8); `docs/progress.md` (PR 7, prompt field names, Follow-ups M1-REC, G2, M1-COST, L11); ADR 0011, ADR 0015; `apps/api/evals/{README.md,run.py,recordings.py}`; `app/llm/{client,factory,fake,pricing}.py`, `app/llm/providers/anthropic.py`, `app/config.py`, `app/extraction/pipeline.py`; `.github/workflows/{ci,migrate,deployed-check}.yml`; `tests/test_ci_workflow.py`, `tests/evals/test_run.py`, `tests/conftest.py`, `tests/extraction/test_spreadsheet_gaps.py`; `.github/pull_request_template.md`; `.claude/settings.json`.

## Goal
`uv run python -m evals.run --live [--record]` runs the eval set against the real Anthropic adapter, with a cost cap and an explicit go-ahead. `--record` writes cassettes only where the M1-REC guard allows and only against the pinned prompt hashes. A manual `evals-live.yml` workflow runs it with the `evals` environment's key. CI's `evals` job stays a secret-free replay, and its path filter now also covers `.github/workflows/**` (G2).

### Acceptance criteria (testable)
1. `ci.yml`: the `evals` filter is exactly `apps/api/app/{prompts,extraction,llm}/**`, `apps/api/evals/**`, `.github/workflows/**` (plus Q-PR8-7 if accepted). The job still has no `secrets.`, `vars.`, `env:` or `permissions:`, and still runs exactly `uv run python -m evals.run --replay --fail-on-regression`. `ci-ok.needs` lists `evals`. `EVALS_MAY_FAIL` and the `baseline` step are byte-identical. All of this is pinned by `tests/test_ci_workflow.py`.
2. `evals-live.yml`: the only trigger is `workflow_dispatch`. It has `permissions: contents: read` only, one job, `environment: evals` as a literal, and `secrets.LLM_API_KEY` exactly once, in the `env` of the eval step. No `${{ inputs.* }}` / `${{ github.event.* }}` appear inside a `run:` script. It never passes `--include-private`, and its artifacts exclude `recordings/private/**`. Pinned by tests.
3. `--live` builds the client through `app.llm.factory.create_llm_client(Settings())`. Exit 10 if the key, either model or the model's price is missing, or if `LLM_PROVIDER` is not `anthropic`. The key value never shows up in stdout, stderr, reports, cassettes or `run.json`: a test plants a marker key and checks all five.
4. Cost: `--live` requires `--max-cost-usd X` (0 < X ≤ 20). The runner prints the plan first (case count per input type, max calls, a worst-case estimate). Without `--yes` it then exits 11 with **zero** provider requests. During the run, a call whose reserve would push spend over the cap is never sent: exit 14. A provider error stops the run: exit 15. Calls are sequential.
5. `--record` (only with `--live`) refuses before any request: exit 12 if `extract_po/v1` ≠ `605c788c23ff…f67c` or `map_columns/v1` ≠ its pinned hash; exit 13 if any selected case fails `check_recordable`, its recording folder already exists, or `run.json` exists with other settings. Each case is also guarded at write time. A refused case writes nothing: no file, no folder. Tests for both.
6. `RecordingLLMClient` cannot write without a guard: `before_write` is a required argument, called with the exact cassette path right before an exclusive-create write. `recordings.write_run` is bound to `run.RECORDINGS_DIR` and guarded the same way.
7. `--live` without `--record` scores, reports and writes nothing under `recordings/`. With `--include-private --record`, private cassettes land only under `recordings/private/<case>/`.
8. After `--record`, the runner replays the cassettes it just wrote (no network) and requires the same score. Otherwise exit 16.
9. No test opens a network connection or builds `AnthropicLLMClient` except over an `httpx2.MockTransport`. The committed repo still exits **22** with the exact PR 6 line, and the three PR 9 tests are **unchanged**. `evals/recordings/` and `evals/baseline.json` are not committed.
10. `ruff check`, `ruff format --check`, `mypy app tools evals`, `pytest` are green. `evals` is red (22) and accepted by `ci-ok` on `m1/engine`, as today.

## Decisions (justified)

### D1. G2: add `.github/workflows/**` to the `evals` filter now. It is safe.
- A `pull_request` run takes `ci.yml` **from the PR's merge commit**, so the filter that applies is the one on the PR's base plus its own changes. PR 8 changes `ci.yml` on `m1/engine` only.
- **PRs into `dev`** keep using `dev`'s `ci.yml` (no workflows path in its filter) until the final `m1/engine → dev` PR. That PR touches `apps/api/evals/**` anyway, so `evals` runs on it whatever the filter says, and it must be fully green (PR 9 recordings + baseline). G2 adds no new red state on `dev`.
- **After M1 is on `dev`**, a workflow-only PR runs replay. Replay doesn't depend on workflow files, so it is green as long as the committed recordings match. The cost is 1 to 3 CI minutes.
- **PRs into `m1/engine` between PR 8 and PR 9** that touch only workflows now run `evals`. It exits 22, which `EVALS_MAY_FAIL` accepts (base `m1/engine`, no baseline). The same holds for a `dev → m1/engine` sync PR.
- G2's original reason to wait ("no key yet") is gone: replay needs no key.
- T1 checks `git show origin/dev:.github/workflows/ci.yml` to confirm `dev`'s filter has no workflows path. If it unexpectedly has one, we stop and ask.

### D2. Live settings and client
- `Settings()` (env, plus the repo `.env` locally, as everywhere else) → `create_llm_client` → `AnthropicLLMClient`. The key is a `SecretStr` and is never formatted. The current `os.environ` check in `run.py` goes away.
- New `app.extraction.pipeline.pipeline_settings(settings) -> PipelineSettings`:
  - extraction = (`LLM_EXTRACTION_MODEL`, `LLM_MAX_OUTPUT_TOKENS`, `LLM_EFFORT`);
  - mapping = `column_mapping.mapping_settings(LLM_MAPPING_MODEL)`.
  - It lives in `app/` so PR 14's worker uses the same function.
- Exit 10 ("live configuration incomplete", names only): no key, no extraction or mapping model, a model missing from `pricing.PRICES` (the cost can't be bounded), `LLM_PROVIDER=fake`, or `Settings` validation fails (its errors hide input).
- One `asyncio.run` around the whole live run, cases one after another. Replay keeps `complete()` with no loop.

### D3. Cost safety
- **Budget wrapper** `evals/live.py:BudgetedClient(inner, cap)`. Before each call it computes a reserve: `max_output_tokens` × the output rate, plus an input estimate (text characters ÷ 2 + 2,000 tokens per image, at the input rate). If spent + reserve > cap, it raises `BudgetExceeded` and the request is never sent (exit 14). After each call it adds the actual `cost_usd`.
- Max calls are 2 per case (schema retry). SDK transport retries are 429/5xx only, which are not billed, and a timed-out request is never re-sent (ADR 0011). Calls are sequential.
  - **Corrected after `sec` L3 (2026-11-30):** the SDK also retries 408/409 and connection errors, which may be billed, and only the final attempt's cost is returned. Each reserve is therefore multiplied by `1 + LLM_MAX_RETRIES` (default 2: 3×), in `BudgetedClient` and in the plan's worst case.
- **Before any request**, stdout shows: cases per input type, the private count, max calls, the worst-case USD (Σ reserves × 2) and the cap. Rough numbers for the 85 cases:
  - worst case ≈ $17 (47 non-sheet cases × 2 × 16k output tokens on Sonnet);
  - typical ≈ $2–4;
  - the Anthropic workspace limit is $20/month (M1-COST).
- `--yes` is required to start. Without it the run exits 11 after the plan, with zero requests. The dispatch is the go-ahead in `evals-live.yml`, which passes `--yes`.
- `--max-cost-usd` is required with `--live` (no default). Above 20 it is a usage error (2), so a typo like 200 never starts.
- `--case NAME` (repeatable, `--live` only, public committed names only) runs a subset. Use it for a one-case smoke run before the full run, or to resume after exit 14.
- `--live` with `--fail-on-regression` or `--write-baseline` is a usage error (Q-PR8-5). The baseline always comes from a deterministic replay of the recordings (Q-PR7-11).

### D4. Recording: one guarded write path (M1-REC)
- `app/llm/fake.py:RecordingLLMClient(inner, directory, *, before_write: Callable[[Path], None])`, with no default. Per call:
  1. inner call;
  2. `before_write(path)`;
  3. `mkdir`;
  4. `before_write(path)` again, because the folder now exists and the link checks see it;
  5. write with `open(path, "x")`. Exclusive create never overwrites and never follows a planted link.
- A refusal raises before step 3, so nothing is created. The type checker forces every caller to supply a guard.
- `evals/recordings.py`:
  - `record_client(case, meta, inner)` is the **only** constructor the runner uses, with `before_write = partial(check_recordable, case, meta)`. A test asserts `run.py` / `live.py` never name `RecordingLLMClient` directly.
  - `write_run(settings)` loses its path parameter and always writes `run.RECORDINGS_DIR / "run.json"` through `check_run_writable()`: no link below `recordings/`, and either no file yet or byte-equal content. Test helpers that need a `run.json` elsewhere write it with a test-only helper.
  - `preflight_record(cases)` runs `check_recordable` for every selected case on its future cassette folder. It also checks that no case folder exists yet and that `run.json` is absent or equal. It runs before the first request (exit 13), so nothing is spent on a run that would be refused halfway.
- A run stopped by 14 or 15 leaves the cassettes it already wrote. A partly recorded case fails replay with a loud 22. To resume, delete that case's folder and use `--case`.

### D5. Pinned prompt hashes for recording
- `evals/recordings.py:RECORDING_PROMPTS = {"extract_po/v1": "605c788c23ff50762a16e720be3d6d80a0ecead332805a9b1942818bcb90f67c", "map_columns/v1": "<pinned in T3>"}`. **Verified:** `tests/extraction/test_spreadsheet_gaps.py:27` pins `EXTRACT_PO_V1_SHA256 = "605c788c…"`, and `progress.md` records `605c788c…` as the hash after #34.
- **`map_columns/v1` has no pin today.** T3 adds `MAP_COLUMNS_V1_SHA256` next to `EXTRACT_PO_V1_SHA256` (literal, computed with `load_prompt("map_columns", 1).sha256`; no prompt change).
- One test asserts `RECORDING_PROMPTS` equals both test literals. Changing a prompt therefore means editing two places on purpose.
- `--record` loads both prompts and compares hashes before anything else that costs money: exit 12 if they differ (the names and both short hashes are printed, nothing else). This also catches a local uncommitted prompt edit.
- `run.json` gains `"prompts": {"extract_po/v1": sha, "map_columns/v1": sha}`, changed in place (`recordings_version` stays 1; no `run.json` was ever written for real). Replay checks it against the loaded prompts. A mismatch is 22 with "recordings were made with another prompt". This check runs after the folder check, so the committed repo's PR 6 line is unchanged.

### D6. Exit codes (README table rewritten; all distinct and non-zero)
| Code | Meaning | When |
|---|---|---|
| 2 | usage, as today, plus: `--record` without `--live`; `--live` with a baseline flag; `--max-cost-usd` missing / ≤ 0 / > 20 / not a number; `--case` or `--yes` without `--live`; `--case` naming no public committed case | first |
| **10** | **live configuration incomplete** (was: no key) | before fixtures |
| **11** | **live not confirmed**: plan printed, no `--yes`, zero requests (was: "not implemented", gone) | last check before the first request |
| 12 (new) | `--record`: a prompt hash differs from `RECORDING_PROMPTS` | after 21 |
| 13 (new) | `--record`: refused by the guard (preflight or at write time), a case folder already exists, `run.json` differs | after 12 |
| 14 (new) | live budget reached: the next call was not sent | during the run |
| 15 (new) | live provider error (`llm_auth`, `llm_rate_limited` / `llm_unavailable` after SDK retries, `llm_timeout`, `llm_bad_request`): run stopped | during the run |
| 16 (new) | `--record`: the written cassettes don't replay to the same score | after the run |
| 20 / 21 / 22 / 23 / 24 / 40 | unchanged (22 also covers the `run.json` prompt mismatch, replay only) | — |

Order: 2 → 10 → 20 → 21 (static) → 12 → 13 (preflight) → 11 → requests (21 parse, 13, 14, 15) → score → report → 16.

### D7. `--live` and private cases
- `--live` alone writes only the report, under `evals/reports/` (gitignored). The report and its file name carry `mode: live`.
- `--live --include-private` is allowed locally. Private names stay hidden, the plan line says "N private case(s) will be sent to the provider", and the report is outcome-only. With `--record`, private cassettes go only to `recordings/private/<case>/`, through the same guard.
- `evals-live.yml` never passes `--include-private`, and its checkout has no private fixtures (they are untracked).

### D8. `evals-live.yml` (owner `devops`)
Skeleton (exact text pinned by tests):
```yaml
name: evals-live
on:
  workflow_dispatch:
    inputs:
      record: { description: "Write cassettes (uploaded as an artifact)", type: boolean, default: false }
      max_cost_usd: { description: "Hard cap in USD (max 20)", type: string, default: "5" }
      cases: { description: "Optional: space-separated public case names", type: string, default: "" }
permissions:
  contents: read
concurrency: { group: evals-live, cancel-in-progress: false }
defaults: { run: { shell: bash } }   # pipefail
jobs:
  live:
    if: github.actor == github.repository_owner && github.triggering_actor == github.repository_owner
    runs-on: ubuntu-latest
    timeout-minutes: 90
    environment: evals
    defaults: { run: { working-directory: apps/api } }
    steps:
      - checkout (pinned SHA, persist-credentials: false)
      - setup-uv (pinned, 0.13.7); run: uv sync --frozen
      - name: No private fixtures or recordings in the checkout
        run: test ! -e evals/fixtures/private && test ! -e evals/recordings
      - name: Live eval
        env:   # the only step with the secret
          LLM_API_KEY: ${{ secrets.LLM_API_KEY }}
          LLM_PROVIDER: anthropic
          LLM_EXTRACTION_MODEL: ${{ vars.LLM_EXTRACTION_MODEL }}
          LLM_MAPPING_MODEL: ${{ vars.LLM_MAPPING_MODEL }}
          LLM_EFFORT: ${{ vars.LLM_EFFORT }}
          LLM_MAX_OUTPUT_TOKENS: ${{ vars.LLM_MAX_OUTPUT_TOKENS }}
          RECORD: ${{ inputs.record }}
          MAX_COST_USD: ${{ inputs.max_cost_usd }}
          CASES: ${{ inputs.cases }}
        run: |   # inputs only via env, validated here and again by the runner
          [[ "$MAX_COST_USD" =~ ^[0-9]{1,2}(\.[0-9]{1,2})?$ ]] || { echo "::error::max_cost_usd"; exit 2; }
          [[ "$CASES" =~ ^[a-z0-9_ -]*$ ]] || { echo "::error::cases"; exit 2; }
          args=(--live --yes --max-cost-usd "$MAX_COST_USD")
          [ "$RECORD" = "true" ] && args+=(--record)
          for c in $CASES; do args+=(--case "$c"); done
          uv run python -m evals.run "${args[@]}" | tee -a "$GITHUB_STEP_SUMMARY"
      - upload-artifact (pinned v4.6.2) if: always(): name evals-live-report, path apps/api/evals/reports/, retention-days 14, if-no-files-found: ignore
      - upload-artifact if: success() && inputs.record: name evals-live-recordings, path: |
            apps/api/evals/recordings/
            !apps/api/evals/recordings/private/**
          retention-days 7, if-no-files-found: error
```
- The step summary is the console summary: counts and rates only, pinned since PR 7.
- Artifacts:
  - the report holds values of public synthetic cases only;
  - the recordings (with `run.json`) are what PR 9 downloads and commits;
  - neither can hold a private case: none exists in a CI checkout, the flag is never passed, and the path is excluded;
  - neither holds the key: cassettes never carry it (PR 2 test), plus the T7 marker test.
- Not in `ci-ok` (not a PR check). Nothing in `ci.yml` refers to it.

## Files
| File | Change |
|---|---|
| `.github/workflows/ci.yml` | `evals` filter + `.github/workflows/**` (and Q-PR8-7); the G2 comment replaced |
| `.github/workflows/evals-live.yml` (new) | D8 |
| `.github/pull_request_template.md` | Q9 line (Q-PR8-9) |
| `apps/api/evals/run.py` | flags `--record`, `--max-cost-usd`, `--yes`, `--case`; exit codes D6; live branch; `EXIT_LIVE_NOT_IMPLEMENTED` removed, `EXIT_LIVE_NO_KEY` → `EXIT_LIVE_CONFIG` |
| `apps/api/evals/live.py` (new) | live config check, `BudgetedClient`, plan/estimate, sequential async run, post-record replay check |
| `apps/api/evals/recordings.py` | `RECORDING_PROMPTS`, `record_client`, guarded `write_run`, `check_run_writable`, `preflight_record`, `run.json` `prompts` + replay check |
| `apps/api/evals/report.py` | `mode` in `RunInfo` and the file name; cost spent vs cap |
| `apps/api/app/llm/fake.py` | `RecordingLLMClient` required `before_write`, guard → mkdir → guard → exclusive create |
| `apps/api/app/extraction/pipeline.py` | `pipeline_settings(Settings)` |
| `apps/api/tests/test_ci_workflow.py` | filter test rewritten (G2); `evals-live.yml` tests; template line test |
| `apps/api/tests/evals/test_live.py` (new) | T4–T7 |
| `apps/api/tests/evals/test_run.py` | exit-code set, live tests, combination test (live arms use an injected fake client); **the three PR 9 tests untouched** |
| `apps/api/tests/evals/test_recordings.py`, `replay_support.py`, `test_replay_e2e.py` | guarded writers, `prompts` in `run.json` |
| `apps/api/tests/llm/test_fake.py` | guard argument, refusal writes nothing, no overwrite, planted link refused |
| `apps/api/tests/extraction/test_spreadsheet_gaps.py` | + `MAP_COLUMNS_V1_SHA256` pin (test only) |
| `apps/api/tests/extraction/test_pipeline.py` | `pipeline_settings` |
| `apps/api/evals/README.md`, `docs/decisions/0015-eval-methodology.md`, `docs/decisions/0011-llm-client.md`, `docs/plans/m1.md`, `docs/progress.md` | see Docs |

Not touched: `app/prompts/**` (hashes must stay `605c788c…` and the current `map_columns/v1`), `app/llm/providers/**`, `evals/fixtures/**`, `ci-ok`, `EVALS_MAY_FAIL`, the `baseline` step. Must not exist: `evals/baseline.json`, `evals/recordings/`.

## Tasks (in order; each ends in a passing test)
| # | Owner | Task | Ends with |
|---|---|---|---|
| T1 | devops | `ci.yml` filter (D1), comment; check `dev`'s `ci.yml` with `git show` | `test_evals_path_filter_covers_the_engine_and_the_workflows` (exact set); the existing evals / `ci-ok` / `EVALS_MAY_FAIL` tests unchanged and green |
| T2 | dev | `RecordingLLMClient` guard (D4) | `test_fake.py`: guard called with the exact path before the write; guard raising → no file, **no folder**; existing file not overwritten (`FileExistsError`, nothing changed); a symlink at the cassette path refused (skip where symlinks can't be made); the cassette still has no key or headers |
| T3 | dev | `recordings.py`: `RECORDING_PROMPTS`, map_columns pin, `record_client`, guarded `write_run`, `preflight_record`, `run.json` `prompts` + replay check | pins agree with both test literals; `write_run` refuses a linked `recordings/` and a differing existing file; preflight refuses non-synthetic, a case outside `fixtures/`, a private case aimed at a public folder, an existing case folder; replay with another prompt hash in `run.json` → 22 with the fixed text; committed-repo line unchanged; source test that only `record_client` builds a `RecordingLLMClient` in `evals/` |
| T4 | dev | `pipeline_settings` + live config (D2) | each missing setting → 10 with names only; unknown model price → 10; `fake` → 10; planted key value absent from stdout and stderr; no adapter built on any refusal (`create_llm_client` patched to fail) |
| T5 | dev | `BudgetedClient`, plan, `--yes`, `--max-cost-usd` (D3) | with `FakeLLMClient`: no `--yes` → 11 and zero requests; cap reached → the next request never reaches the inner client, 14; 21 → usage 2; reserve math on a text case and an image case; the plan shows no case names for private cases |
| T6 | dev | `run.py` live wiring, `--case`, D6 order, D7 | `test_run.py` rewritten: exit-code set `{2,10,11,12,13,14,15,16,20,21,22,23,24,40}`; `--live` without `--record` leaves `RECORDINGS_DIR` absent; provider `LLMError("llm_auth")` → 15 and the run stops; `--live` with baseline flags → 2; the combination test still reaches every code and returns 0 only for allowed runs; **three PR 9 tests untouched and green** |
| T7 | dev | `--record` end to end + post-record replay (D4, D5, D8) | real `AnthropicLLMClient` over `httpx2.MockTransport` (oracle answers) for a PDF, an EML and a CSV case: record → cassettes + `run.json` → replay score equals live score → 0; one tampered transport answer between record and replay (nondeterministic fingerprint simulated) → 16; prompt hash patched → 12 with **0 transport requests**; refused case → 13, nothing under `recordings/`; private case → only `recordings/private/<case>/`; marker key absent from cassettes, `run.json`, reports, stdout, stderr |
| T8 | devops | `evals-live.yml` (D8) | `test_ci_workflow.py`: dispatch-only trigger set; `permissions` exactly `contents: read`; `environment: evals`; one `secrets.` reference, in the eval step's env; no `${{` inside `run:`; actions pinned; `persist-credentials: false`; no `--include-private`; artifact path excludes `recordings/private/**`; `cancel-in-progress: false`; actor guard present |
| T9 | devops | PR template line (Q-PR8-9) | test: the template contains the exact line |
| T10 | qa | docs + full local run + mutation pass on guard / budget / exit order | `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy app tools evals`, `uv run pytest` green; `uv run python -m evals.run --replay --fail-on-regression` → 22 with the PR 6 line; hand mutants (guard call removed, guard after write, mkdir before guard, budget check after send, 11 after the first call, pin check skipped) each fail a test |

**Live-test guard:** the runner tests' autouse fixture replaces `socket.socket`. That breaks `asyncio.run` on Windows, where the loop's self-pipe is a localhost socket pair. `test_live.py` uses a narrower guard instead: `socket.getaddrinfo` and `socket.create_connection` fail, and `conftest.py` still blocks the httpx2 transports. The adapter is reached only through `httpx2.MockTransport`.

## Risks
- **R1 committed-repo line drift.** A new check placed before the folder check would change the 22 line. Mitigation: D6 order; the three PR 9 tests run unchanged.
- **R2 accidental real recordings.** A local `--record` in the repo creates `evals/recordings/`, which ends `_entry_point`'s assumption and could be committed by mistake. Mitigation: tests patch every root; reviewers check the diff; T10 runs the CI command last.
- **R3 key exposure in `evals-live`.** Code from the dispatched branch runs with the key in its env. A modified branch copy of the workflow or of `run.py` could exfiltrate it. Mitigation: the owner as required reviewer on `evals` (public repo, Q-PR8-2), approving only after the README checklist (`git diff dev..<sha>` of the workflow, `apps/api/evals`, `apps/api/app/llm`, `pyproject.toml`, `uv.lock` empty or reviewed), only write-access users can dispatch (the owner), the actor guard, the branch policy narrowed to `dev`, `m1/engine` and `feature/eval-baseline` (`sec` M3; the last removed after PR 9), a dedicated key with a low workspace spend cap, revoked after each recording session, agent deny rules (Q-PR8-3, extended after `sec` M2; an extra layer only), the secret only on one step, and that step running `uv run --frozen` (`sec` L1).
- **R4 cost overrun.** Mitigation: D3 (cap enforced before sending, `--yes`, ceiling 20, sequential, one-case smoke first) plus the $20/month workspace limit. The input estimate is heuristic. Each call's reserve covers every SDK attempt (`× (1 + LLM_MAX_RETRIES)`, `sec` L3: 408/409/connection retries may be billed but only the final attempt's cost is returned), and the plan's worst case uses the same factor, so a call is sent only if all its attempts fit and the overshoot bound is the cap itself. Residual: a billed attempt before a successful retry is not counted for the later calls (rare; the workspace cap still holds).
- **R5 nondeterministic request content** (a fingerprint that differs between record and replay) would make PR 9's recordings useless. Mitigation: the post-record replay check (16) catches it in the same run.
- **R6 dispatchability.** `workflow_dispatch` works only for a workflow file on the default branch (`dev`). PR 8 lands on `m1/engine`, so `evals-live` can't be dispatched for PR 9 until Q-PR8-1 is settled.
- **R7 Windows event loop vs socket guard.** See the live-test guard above.
- **R7b write-guard race (`sec` L4, accepted 2026-11-30).** Between the second `before_write` and `open(path, "x")` a link could still be planted below `recordings/`. Only a local writer on the same machine can do that, and it could write the file itself; accepted, no code change.
- **R8 `app/llm/fake.py` signature change** ripples into PR 7's test helpers. These are mechanical edits, and the type checker finds every caller.

## Reviewers
- `devops` owns T1, T8, T9; `dev` owns T2 to T7; `qa` reviews and runs T10.
- **`sec`: mandatory, full.** Scope:
  - the `evals-live.yml` secret scope, inputs handling, actor guard and artifacts;
  - the environment settings JSON;
  - key handling in live mode (no print, log, cassette, report or traceback text);
  - the M1-REC guard (no bypass, exclusive create, links);
  - budget enforcement;
  - the `ci.yml` filter change;
  - the agent deny rules proposal.

## CI changes (explicit; called out in the PR body)
1. **`ci.yml`:** the `evals` path filter adds `.github/workflows/**` (G2), plus `apps/api/pyproject.toml` and `apps/api/uv.lock` if Q-PR8-7 = yes. These only add triggers. Unchanged: the evals job's steps and command, `ci-ok`, `ci-ok.needs`, `EVALS_MAY_FAIL`, the `baseline` step. Nothing is weakened.
2. **New `evals-live.yml`:** manual, owner-only, `environment: evals`. It is the only place where an LLM key is used in GitHub Actions. It is not part of `ci-ok`.
3. No repository-level secret or variable. Everything sits in the `evals` environment.

## Owner setup: GitHub environment `evals` (for review; the owner creates it and adds the secret in the web UI, never in chat)
```json
{
  "environment": "evals",
  "wait_timer": 0,
  "reviewers": ["owner (Required reviewers; available: the repo is public)"],
  "prevent_self_review": false,
  "deployment_branch_policy": { "protected_branches": false, "custom_branch_policies": true },
  "deployment_branches": ["dev", "m1/engine", "feature/eval-baseline"],
  "secrets": { "LLM_API_KEY": "<a NEW Anthropic key used only here, in the capped dev workspace>" },
  "variables": {
    "LLM_EXTRACTION_MODEL": "claude-sonnet-5-5",
    "LLM_MAPPING_MODEL": "claude-haiku-5-5",
    "LLM_EFFORT": "medium",
    "LLM_MAX_OUTPUT_TOKENS": "16000"
  }
}
```
- `deployment_branches` (`sec` M3, 2026-11-30): only the branches that need the key, no `feature/*` wildcard. `feature/eval-baseline` is PR 9's branch and is **removed from the policy after PR 9**.
- Before approving a run (required reviewer), follow the checklist in `apps/api/evals/README.md` ("Approving an `evals-live` run"): `git diff dev..<sha> -- .github/workflows/evals-live.yml apps/api/evals apps/api/app/llm apps/api/pyproject.toml apps/api/uv.lock` empty or reviewed; the key's workspace cap low; the key revoked after a recording session.
- The agent deny rules in `.claude/settings.json` (Q-PR8-3, extended in `6aa1c28` after `sec` M2) are only an extra layer, never the control.
- Model ids are the two in `pricing.PRICES`; the owner confirms them.
- `LLM_TIMEOUT_SECONDS` and `LLM_MAX_RETRIES` keep their defaults. They don't enter the fingerprint.
- Effort and max tokens do enter the fingerprint, and `run.json` records them.
- No repository-level `LLM_API_KEY` (m1.md owner action 4).

## Docs to update
- `apps/api/evals/README.md`: Running (live, record, cost flags, PowerShell examples), exit-code table (D6), Recordings (guard path, pins, `run.json` `prompts`), CI (G2, `evals-live`).
- ADR 0015: the CI part as built (replay in CI with G2, `evals-live`, cost controls, record guard path, pinned hashes, post-record replay check); exit codes.
- ADR 0011: one note: `RecordingLLMClient` requires a write guard.
- `docs/plans/m1.md`: PR 8 "as built", plus the dispatch / reviewer findings.
- `docs/progress.md`: the PR 8 entry. **Closes M1-REC, G2, Q-PR7-8.** M1-COST stays open: the worker caps are PR 12/14, PR 8 only caps eval runs. L11 is unchanged (Sentry, M7). Add Next = PR 9.

## Questions for the owner (recommendation first)
1. **Q-PR8-1 Dispatch from the default branch.** GitHub runs `workflow_dispatch` only for a workflow file that exists on `dev` (the default branch). Once it does, a dispatch with `ref: feature/eval-baseline` runs that branch's copy. *Recommend:* after PR 8 merges, `devops` opens a tiny `ci/evals-live-dispatch` → `dev` with the byte-identical `evals-live.yml` and its test (`sec` review). That makes the Q9 link possible for PR 9 and for the final `m1/engine → dev` PR. *Alternative:* PR 9 records on your machine (m1.md allows it), and `evals-live` is only usable after M1 reaches `dev`.
2. **Q-PR8-2 Required reviewer.** `migrate.yml` notes that required reviewers aren't available for this private repo, and GitHub limits that rule for private repos to Enterprise. *Recommend:* check Settings → Environments → `evals`. If "Required reviewers" is offered, add yourself. If not, rely on dispatch being owner-only (write access), the actor guard, the branch policy, the dedicated capped key and Q-PR8-3.
3. **Q-PR8-3 Agent deny rules** (a change to `.claude/settings.json`, which only you can approve): deny `gh workflow run*`, `gh api *dispatches*`, `gh api *pending_deployments*`, and `uv run python -m evals.run --live*` for Bash and PowerShell, so no agent can spend or trigger the key. *Recommend yes.*
4. **Q-PR8-4 Cost controls (D3).** `--max-cost-usd` required (ceiling 20), `--yes` required, sequential calls, workflow default cap $5, and the first PR 9 run with one `--case` as a smoke test. *Recommend as written.*
5. **Q-PR8-5** `--live` never takes `--fail-on-regression` / `--write-baseline`: the gate and the baseline come from a deterministic replay of the recordings. *Recommend yes.*
6. **Q-PR8-6 Artifacts.** Report always (14 days); recordings only with `record` and a successful run (7 days, `recordings/private/**` excluded); PR 9 downloads them and commits. *Recommend yes.*
7. **Q-PR8-7 Dependency changes trigger replay.** Also add `apps/api/pyproject.toml` and `apps/api/uv.lock` to the `evals` filter: a parser or pydantic bump can change the request text, so every fingerprint misses, and today that would only show on the next prompt PR. *Recommend yes* (adds triggers only).
8. **Q-PR8-8 Record safety rules (D4, D5).** `--record` refuses an existing case folder (resume with `--case`), checks hashes against the pinned `605c788c…` / `map_columns/v1`, writes `prompts` into `run.json` (v1 in place), and verifies by replay right after (exit 16). *Recommend yes.*
9. **Q-PR8-9 PR template (Q9).** The template doesn't mention `evals-live` today. Add: `- [ ] Prompt or model change: link to the evals-live run and the baseline diff (N/A otherwise)`. *Recommend yes.*
10. **Q-PR8-10 `--live --include-private`** is allowed locally (hidden names, outcome-only report, private cassettes under `recordings/private/` only) and never in `evals-live`. Real POs still need owner action 3 (provider data terms) first; the README says so. *Recommend yes.*
