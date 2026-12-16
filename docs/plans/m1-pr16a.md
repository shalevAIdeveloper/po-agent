# M1 PR 16a `feature/m1-deploy-prep` (→ `m1/engine`): plan (prepared by `chief`)

> Status: **approved by the owner 2026-12-16**: Q-PR16a-1…16 as recommended, plus an owner addition to Q-PR16a-11 (§5 "Owner addition"). Tasks run T1 → T14 without stopping; the owner is asked again before T15 (the PR).
>
> Scope: the PR 16a row and paragraph of `docs/plans/m1.md` (OD2): `.railway/railway.ts` variables with safe defaults (`EXTRACTION_ENABLED=false`), the runbooks `railway.md` + `supabase-project.md` (the **pre-merge** part and the 16b post-merge order), a deployed smoke script (acceptance criterion 1), the operator tool and runbook for `private.admin_rerun_document` (ADR 0014, M3-RERUN's M1 part). Closes **M1-DEPLOY-COST-LIMIT** and the 16a part of **M1-DEPLOY-VARS**.
>
> Not in scope:
> - any change on Railway or `po-agent-dev`, any live Claude call, any run of the new tools against a hosted target (owner, 16b);
> - `EXTRACTION_ENABLED=true` (16b flips the literal in its own PR, Q-PR16a-16);
> - production (P1), P4 (secret key on the worker), P5 (fair queue), M1-EXEC-ALLOW (after 16b), M1-GRACEFUL-RELEASE, M1-REUPLOAD-AFTER-MISMATCH, M1-S3-PROTOCOL, M1-PARSES-RETENTION;
> - restricting the parse child's network (M1-PARSE-NET, before the pilot; OD16): 16a only prepares the 16b smoke;
> - migrations, prompts, models, the schema, the API's routes, the worker's behaviour, the web app.
>
> Sources: `CLAUDE.md`; `docs/plans/m1.md` (PR 16a/16b rows and paragraphs, OD2, OD9, OD14, OD16, R9, "Integration branch" → "Before opening the final PR" / "After the merge", Owner actions + the 2026-12-07 update); `docs/plans/m1-pr13.md` (Q-PR13-7, Q-PR13-12, R5), `m1-pr14.md`, `m1-pr15.md` ("What remains to close M1"); `docs/progress.md` (PR 11–15 entries; Follow-ups M1-DEPLOY-VARS, M1-DEPLOY-COST-LIMIT, M1-PARSES-HOSTED, M1-STORAGE-DRIFT, M1-PARSE-NET, M3-RERUN, M1-EXEC-ALLOW); ADR 0008, 0012, 0013 ("Storage", "PR 10 verification", "Secrets and variables per service", "Process hardening", PR 11–14 as built), 0014 ("Operator re-run", PR 13/14 as built), 0018.
>
> Code read: `.railway/railway.ts`, `.railway/railway.test.ts`; `apps/api/app/config.py`, `app/main.py` (`require_api_settings`), `app/secret_guard.py`, `app/worker/__main__.py`, `app/worker/process.py`, `app/worker/__init__.py`, `app/db.py` (`get_engine`, `dispose_engine`), `app/storage.py`, `app/api/routes/health.py`; `apps/api/Dockerfile`; `apps/api/tools/{add_member,set_api_role_password}.py` and their tests; `supabase/migrations/20261208164144_admin_rerun_document.sql`, `20261208163826_register_confirm_upload.sql` (signatures), `supabase/tests/12_admin_rerun_document.test.sql`; `.github/workflows/{migrate,ci}.yml`; `.env.example`; `apps/web/src/lib/env.ts`, `apps/web/src/app/upload/route.ts`; `apps/api/evals/{baseline.json,recordings/run.json}`; `.claude/settings.json`; runbooks `railway.md`, `supabase-project.md`, `invite-pilot-user.md`.
>
> Base: `feature/m1-deploy-prep` = `m1/engine` @ `af646b3` (PR 15 merged as #49).

## Goal
Everything the owner needs to take `m1/engine` to Railway `dev` and `po-agent-dev` safely is in the repo, tested offline: the IaC declares every variable the deployed code reads (safe defaults, extraction off), the runbooks give one ordered list for **before** and **after** the `m1/engine → dev` merge, and three owner-only tools exist (deployed smoke, hosted storage checks, audited re-run). **No change to Railway or `po-agent-dev`, no live LLM call.**

### Acceptance criteria (testable)
1. **IaC gaps closed.** `railway.ts` for `dev` declares, with tests in `railway.test.ts`:
   - worker `EXTRACTION_DAILY_COST_LIMIT_USD` = `"5"` (OD14; `0 < x ≤ 50`, `config.py` `COST_LIMIT_MAX_USD`);
   - api `EXTRACTION_DAILY_LIMIT_PER_ORG` = `"200"` (OD14; integer 1–1000, `DAILY_LIMIT_MIN/MAX`);
   - worker `LLM_EFFORT` = `"medium"` and `LLM_MAX_OUTPUT_TOKENS` = `"16000"`, equal to `evals/recordings/run.json` → `extraction` (Q-PR16a-2);
   - `EXTRACTION_ENABLED` stays `"false"`; no `STORAGE_BUCKET` and no `WORKER_LEASE_SECONDS` (Q-PR16a-1, Q-PR16a-2).
   - Tests: exact variable lists per service (api, worker, web); each cap only on its own service; never `SUPABASE_SECRET_KEY`, `LLM_*`, `ALLOW_LIVE_LLM`, `LLM_FAKE_SCRIPT`, `ANTHROPIC_*`, `*JWT_SECRET` on api or web; never `ALLOW_LIVE_LLM`, `LLM_FAKE_SCRIPT`, `ANTHROPIC_*`, `*JWT_SECRET` on the worker; bounds of each literal.
2. **Python agrees with the IaC.** A pytest reads the literals declared in `railway.ts` and validates each through `Settings` (the real validators), so a bound changed on one side fails CI (D2).
3. **Re-run tool** `tools/rerun_document.py`: re-runs one `failed` document through `private.admin_rerun_document` over the `postgres` session-pooler connection (hidden prompt), `--confirm-host` for any non-local host, actor/reason validated locally with the function's bounds, every SQLSTATE mapped to a fixed message, nothing from the document printed but id, org id, status and error code. Unit tests + an integration test on the local stack.
4. **Deployed smoke** `tools/deployed_smoke.py` (acceptance criterion 1 of m1.md, run by the owner in 16b): signs in with a hidden password prompt, uploads one committed synthetic fixture per type (PDF, PNG, JPG, XLSX, CSV, EML) **one at a time** to the deployed API, and passes when each reaches `extracted` (its `parsed` validates against `po_extraction.v1`) or `failed` with a known code within 120 s of its upload. Prints no token, password, email or document content. Unit tests over `httpx.MockTransport` only.
5. **Hosted storage check** `tools/hosted_storage_check.py` (16b, owner): R9 cross-org refusals with two users, members refused on `parses` (M1-PARSES-HOSTED, member part), M1-STORAGE-DRIFT (own pending read-back through a real API resume) and the signed-upload lifetime (`exp − iat` only). Unit tests over `MockTransport` + an integration test against the local stack (the positive control: every check passes locally).
6. **Runbooks.** `railway.md` gets §8 "M1 deploy" with (a) the pre-merge list and (b) the 16b post-merge order; §4a and §7 corrected; `supabase-project.md` gets §4c "M1 hosted checks"; new `docs/runbooks/rerun-document.md`. Every owner step says where, what, why and how to verify (names and lengths only for secrets).
7. **Docs.** `m1.md` (16a as built; owner action 5 and the 16b paragraph corrected), ADR 0013 "PR 16a as built", `progress.md` (PR 16a entry; M1-DEPLOY-COST-LIMIT closed; M1-DEPLOY-VARS 16a part done).
8. **No CI change** (new tests are collected by the existing `api`, `db` and `images` jobs). `ci-ok` fully green.

## Answers to the questions this plan had to settle (verified in code)

### 1. Every variable the deployed code reads vs what `railway.ts` declares
| Setting (`config.py`) | Who needs it | Required when | In `railway.ts` today | 16a |
|---|---|---|---|---|
| `APP_ENV`, `LOG_LEVEL` | api, worker | `APP_ENV` must be `dev`/`prod` in the image (`PO_DEPLOYED=1`) | both | — |
| `DATABASE_URL`, `DATABASE_CA_CERT`, `SUPABASE_URL`, `WEB_ORIGIN` | api, worker | outside local (`REQUIRED_OUTSIDE_LOCAL`) | both (worker CA = reference to api's) | — |
| `SUPABASE_PUBLISHABLE_KEY` | api | outside local (`API_REQUIRED_OUTSIDE_LOCAL`, `main.py` `require_api_settings` → `startup.refused`) | api, `preserve()` (PR 11) | — (value: owner, **before the merge**) |
| `EXTRACTION_DAILY_LIMIT_PER_ORG` | api | outside local (same check) | **missing** | add `"200"` (gap 1) |
| `EXTRACTION_ENABLED` | worker | — (default false) | `"false"` | — |
| `EXTRACTION_DAILY_COST_LIMIT_USD` | worker | `EXTRACTION_ENABLED=true` (`missing_worker_settings`, exit 7) | **missing** | add `"5"` (gap 2, M1-DEPLOY-COST-LIMIT) |
| `SUPABASE_SECRET_KEY` | worker (dev only) | enabled (exit 7); the **api refuses it on dev** (`API_REFUSES_IN`) | worker, `preserve()` | — |
| `LLM_API_KEY`, `LLM_PROVIDER`, `LLM_EXTRACTION_MODEL`, `LLM_MAPPING_MODEL` | worker | enabled (exit 7; models must be priced) | worker | — |
| `LLM_EFFORT`, `LLM_MAX_OUTPUT_TOKENS` | worker | never (defaults `medium`, 16000) | missing | add, pinned to `run.json` (Q-PR16a-2) |
| `WORKER_LEASE_SECONDS` | worker | never (default 1500, validated ≥ the run floor 1455 s) | missing | **not declared** (Q-PR16a-2) |
| `LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES`, `WORKER_POLL_INTERVAL_SECONDS` | worker | never | missing | not declared (code defaults; not in ADR 0013's list) |
| `STORAGE_BUCKET` | nobody | — | missing | **not declared**: it is a constant (`app/storage.py` `STORAGE_BUCKET = "documents"`, Q-PR13-7; `.env.example` says so) (Q-PR16a-1) |
| `ALLOW_LIVE_LLM`, `LLM_FAKE_SCRIPT` | local only | ignored / refused deployed | absent | test: never declared |
| web `NEXT_PUBLIC_API_URL`, `NEXT_PUBLIC_SUPABASE_URL`, `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` | web | build + runtime (`lib/env.ts`) | all three | — |

- **Web needs nothing new.** `/upload` (ADR 0018) forwards to `env.NEXT_PUBLIC_API_URL` server-side; `lib/env.ts` reads only the three public variables, all declared.
- **Values equal to a code default** (asked): declare when the value is an operator knob the owner sets per environment (the caps, OD14) or part of the eval condition that must match a committed artefact (models, effort, max tokens: `run.json`); don't declare when the code derives and validates it from other settings (the lease: a declared `1500` would turn into a startup failure the day `LLM_TIMEOUT_SECONDS` grows, PR 12 R5). Remember `config apply` removes dashboard-only variables, so anything undeclared can't be tuned in the dashboard either.

### 2. What happens at the `m1/engine → dev` merge (the pre-merge part)
Verified from the code and the workflows; what is not verified is marked.
- **Migrations are applied by the merge itself.** `migrate.yml` runs on every push to `dev` that changes `supabase/migrations/**` with `APPLY = github.event_name == 'push'` → apply, histories check, advisors. m1.md's 16b text ("`migrate` dry run → apply" as owner steps after the merge) contradicts this (F2). The owner's approval of the migrations is the merge.
- **Railway waits for `migrate`.** Each service uses `checkSuites: true`; runbook §6 says Railway waits for the GitHub Actions runs on the commit, "`migrate` when it runs — a failed migration blocks the deploy". The CI part was observed on 2026-11-12; **waiting on a `migrate` run has never been observed (unverified)**. If Railway did not wait, the new api could serve `/documents` for a minute before the tables exist (500s), and the worker is disabled: low impact.
- **`railway.ts` is not read by Railway from git.** `railway config plan/apply` evaluates the file in the owner's local checkout (runbook §3, §6). The rule "plan/apply only from an up-to-date `dev` after the merge" is ours (§6), so the applied state always equals `dev`'s file. Before the merge, `dev`'s file declares neither `SUPABASE_PUBLISHABLE_KEY` nor `EXTRACTION_DAILY_LIMIT_PER_ORG` for the api (both come with `m1/engine`), so **any `config apply` between setting them by hand and the merge would delete them** (runbook Notes: apply removes dashboard-only variables).
- **The api's first M1 deploy needs both variables already set.** `create_app` → `require_api_settings` refuses to start outside local without `SUPABASE_PUBLISHABLE_KEY` and `EXTRACTION_DAILY_LIMIT_PER_ORG` (names only, `startup.refused`). The api has a health check (`/health`, 60 s; `/health` touches no DB), so a refused start leaves the **previous** api deployment serving (Q-PR13-12; Railway's behaviour as documented there, not re-observed). Hence: the owner sets both by hand **before** the merge (Q-PR16a-4), and 16a declares them (`preserve()` / `"200"`), so the post-merge `apply` adopts instead of deleting them.
- **The api must not see an admin key on dev.** `secret_guard` refuses, under `APP_ENV=dev`, a `SUPABASE_SECRET_KEY` variable, any `*JWT_SECRET` variable, any value containing `sb_secret_`, or a `service_role`/`supabase_admin` JWT anywhere in any value. Pasting the secret key into the api's `SUPABASE_PUBLISHABLE_KEY` would also fail `Settings`' `^sb_publishable_` pattern. Fail-safe, but it would block the deploy.
- **Old code with the new variables is harmless.** pydantic-settings only reads environment variables that match a field, so the pre-M1 api on `dev` ignores the two new ones (verified for the library; `dev`'s exact `Settings` not re-read: no shell in this session).
- **The worker's first M1 deploy is the merge.** With today's Railway variables (no `EXTRACTION_ENABLED` → default false), `__main__._main` runs: P4 scan (refuses only under `prod`), `Settings()` (needs the four `REQUIRED_OUTSIDE_LOCAL`, which the 0.5c worker already has), `check_exec()`, then `worker.disabled` and nothing else: **no engine is created** (`get_engine` is lazy; `dispose_engine` is a no-op when none exists), so the leftover `DATABASE_URL` reference to the api's `po_api` URL is never used and never logged. If `EXTRACTION_ENABLED` were `true` by mistake: `missing_worker_settings` exits 7 before any connection (no cost limit, secret key or LLM key yet), and a `po_api` URL would exit 4 before connecting. Safe either way, but a restart loop.
- **Restart-loop risk at the merge, not at 16b's apply (F3).** `check_exec` is fail-closed (exit 3 on a shell or unreadable parent) and runs with extraction off too. The start command (`python -m app.worker`) is unchanged since 0.5c, and whether Railway execs it directly is **not verified** (ADR 0013 "Process hardening"). The worker has no health check, so a crash-looping new worker *replaces* the old one (restart policy ON_FAILURE, 5 retries). m1.md places the restart-loop check after 16b's apply; it must happen **right after the merge**, and can be **pre-checked** on today's worker: `railway ssh` → `cat /proc/1/comm` must print `python` (Q-PR16a-10; `railway ssh` availability on this plan/CLI is **unverified**).
- **`railway.md` §7 is stale for M1 (F5).** It checks the worker log for `worker.started`, which the M1 worker logs only when extraction is on (`app/worker/__init__.py`). With extraction off the lines are `worker.process` then `worker.disabled`.
- **`preserve()` on a variable that doesn't exist yet** (`SUPABASE_SECRET_KEY`, `LLM_API_KEY` on the worker): what `config plan` shows and whether `apply` creates anything is **unverified** (PR 11 R4). The runbook says to read those lines and stop on anything other than "keep" / "no value".
- **`config plan` redacts values** (runbook §3), so literals are checked by reading `railway.ts` on `dev` (and its tests), not the plan.

### 3. Deployed smoke (acceptance criterion 1)
- **Python, `apps/api/tools/deployed_smoke.py`** (Q-PR16a-6). It can import `app.extraction.schema` to validate `parsed`, reads the committed fixtures, and follows the existing tool pattern. `tools/` never ships in the image (A17, `.dockerignore` allow-list).
- **Sign-in:** `POST {SUPABASE_URL}/auth/v1/token?grant_type=password` with the publishable key; email from `--email` (never printed); password from `getpass` only (no env variable, no argument; non-interactive → refuses, as `set_api_role_password`). After the prompt it prints `received N chars` only. The access token stays in memory; one sign-in serves the whole run (≤ 15 min < the 1 h token lifetime).
- **Target guard:** `--api-url` and `--supabase-url` must be https unless localhost; `--confirm-host <api host>` required for any non-local API (as `add_member`); the publishable key must start with `sb_publishable_` (a `sb_secret_` value is refused before any request).
- **Before the first upload** it prints the plan: target host, org id, the six cases, "the deployed worker makes about 6–8 live model calls (estimate ≤ $0.50; the org's daily cap is $5)" and asks `y/N`.
- **One at a time** (the worker runs one job per process and one replica, ADR 0013): upload → poll `GET /documents/{id}` every 3 s → final within 120 s of the upload's response, then the next. A parallel upload would queue the sixth file behind five others and fail the 2-minute rule for the wrong reason.
- **Pass per file:** `extracted` and `GET /documents/{id}/extraction` returns `schema_version == "po_extraction.v1"` with `parsed` valid under `PurchaseOrderExtraction` (Pydantic, the source the committed JSON Schema is generated from); or `failed` with an `error_code` from the known set (worker codes + input codes, imported from the app, never typed again). `failed` passes criterion 1 but prints `WARN` (a synthetic case shouldn't fail). **Fail:** timeout, `extracting` + `spend_limit_reached`, unknown code, schema invalid, any HTTP error (code only).
- **Duplicates:** a 200 `duplicate: true` means the file was already in that org; its timing can't be measured. Default: the run fails with "use a fresh org"; `--allow-duplicates` reports the existing document's final state as `not timed` (Q-PR16a-7).
- **Output:** per file one line: type, case name, document id, final status, error code, seconds, `schema: valid|invalid`. Never `parsed`, filenames from the API, tokens, the email or the password. Exit 0 only if all six pass.
- **Fixtures (Q-PR16a-7):** `pdf_grid_basic` (as the e2e), `scan_png_screenshot`, `scan_jpg_phone_photo`, `xlsx_extra_columns`, `csv_comma_quoted_fields`, `eml_plain_inline_table`. A test checks each exists, is `synthetic: true` and detects as its type through the real `detect` function (no parse child).
- **Run only by the owner:** not referenced by any workflow; agent deny rules (Q-PR16a-12); docstring and runbook say so.
- **Offline tests:** `httpx.MockTransport` for Auth and the API (status sequences, timeouts with an injected clock, duplicate, refusals, schema invalid); canaries: a marker password, token and email never appear in stdout/stderr or exception text; `trust_env=False`; non-https and missing `--confirm-host` refused before any request.

### 4. What can be scripted for the hosted storage checks, and what stays manual
| Check | Scripted (`tools/hosted_storage_check.py`, owner) | Manual (runbook) |
|---|---|---|
| **R9** user B can't INSERT into org A's prefix (an existing document path and a random one), A can't into B's | yes: Storage API with each user's JWT, expect refusal (400 body `statusCode` 403, or 4xx) | — |
| **R9** no member reads any object after `received` (own and other org): `GET /object/authenticated`, sign download, list, info | yes | — |
| **R9** API cross-org: B's `GET /documents/{A's id}` with either org → 404 | yes | — |
| **M1-PARSES-HOSTED** member read / sign / list / public URL of `<org>/<doc>/parse.v1.json` refused (after the worker wrote one) | yes (run again after extraction is on) | bucket row (private, 20971520, `{application/json}`) and "no policy mentions `parses`": SQL editor, read-only query (`supabase-project.md` §4c) |
| **M1-STORAGE-DRIFT** own pending read-back → the API's resume answers 201/200, not 409 `upload_incomplete`; sign download of the pending object refused | yes, **needs a pending row** (below) | note the hosted storage-api version if the dashboard shows it (location unverified) |
| **Signed-upload lifetime** = 2 h (`exp − iat` of a signed **upload** token for the pending row) | yes, prints the number only | TUS `Upload-Expires` (optional in the tool if the local probe P4 shows the header; else manual note) |
| `private` not among the exposed schemas | — | Dashboard → Data API settings |
| A `postgres`-owned definer reads `storage.objects` on hosted (`sec` L4) | implied by any successful `confirm_upload` (the smoke) | — |
| **M1-PARSE-NET** worker `exec`ed (PID 1 / PPID 0), child can't fork, can't read the worker's `/proc/<pid>/environ` | worker log `worker.process` (exists); the child checks via a fixed `railway ssh` snippet, validated locally in Docker first (P3) | `railway ssh` (owner) |

- **The pending row.** No public route leaves a document in `awaiting_upload`: `POST /documents` registers, uploads and confirms in one request, and `private.register_document` isn't exposed through the Data API. So the tool needs a DB connection for one call. *Recommend* the **`po_api`** session-pooler string (hidden prompt): the tool does exactly what the API does (`set local role authenticated`, `request.jwt.claims` = the claims of the user's own token it just obtained, `select … from private.register_document(…)`), so it has no power the deployed API lacks; `postgres` would be the stronger secret (Q-PR16a-9). Then: sign an upload for that path (lifetime), PUT the bytes through the signed URL, `GET /object/authenticated` own pending → 200 and same SHA-256, sign download → refused, then `POST /documents` with the same file → the API resumes, reads back and confirms (201/200 `received`). A drifted `storage.operation` makes that last step 409 `upload_incomplete`.
- **Order in 16b:** the storage check runs **before** `EXTRACTION_ENABLED=true` (no model call: the confirmed document waits in `queued`), in org B with a case **not** in the smoke set; the `parses` part runs again after the smoke.

### 5. Re-run tool (`private.admin_rerun_document`)
- **Connection:** the function is in `private` (not exposed) and **no client role has EXECUTE**, `service_role` included (pgTAP 12), so `add_member`'s Data API pattern can't reach it. It runs as its owner `postgres` over the session pooler, like `set_api_role_password`: hidden prompt for the `postgres` string, `parse_admin_url` reused (user must be `postgres`, no weak `sslmode`, TLS verify-full with `--ca-file`), `asyncpg` with `statement_cache_size=0`, 15 s connect timeout.
- **Who:** the owner only (the `postgres` secret). Agent deny rule (Q-PR16a-12).
- **Args:** `--document <uuid>` (canonical lower-case UUID), `--actor` (1–200 after trim), `--reason` (3–500 after trim), both refused if they contain control or format characters (`Cc`, `Cf`, `Zl`, `Zp`: the audit log stays readable), `--confirm-host <pooler host>` for any non-local host, `--ca-file`.
- **Preflight (read-only, same connection):** `select status, error_code, org_id from public.documents where id = $1` → prints those three and the id, never the filename or anything else; warns that a re-run makes a new extraction (a live model call unless the code is an input refusal) and asks `y/N`.
- **Call:** one READ COMMITTED transaction, `select document_id, job_id from private.admin_rerun_document($1::uuid, $2, $3)` with bind parameters. Messages: `P0422` "not rerunnable: the document isn't failed, failed with upload_mismatch (upload it again: M1-REUPLOAD-AFTER-MISMATCH), already has a live job, or doesn't exist"; `P0400` invalid actor/reason; `P0425` isolation; `42883`/`3F000` "not deployed (migrations not applied?)"; anything else: class name only. Success: `Re-run queued: document <id>, job <id>. Audit row written.`
- **Owner addition (2026-12-16, Q-PR16a-11):** the tool refuses to run when the target is not the dev project (`ynscpsuhflxyklsfhdei`), even with `--confirm-host`: the pooler user must be `postgres.ynscpsuhflxyklsfhdei` (Supavisor form) or the host `db.ynscpsuhflxyklsfhdei.supabase.co`; local hosts (`127.0.0.1`, `localhost`) stay allowed for the integration test. It never prints or logs the password or the full URL (only the host, after the check); a test pins both (wrong ref refused before any connection, with `--confirm-host` given; a canary password and the full URL absent from stdout, stderr, log records and exception text).
- **Tests:** unit (fake connection: argument validation, every SQLSTATE mapping, the preflight, the confirmation, nothing printed but the allowed fields, the URL never echoed); integration on the local stack (`INTEGRATION_DATABASE_URL`): a failed document gets a queued job and one audit row with trimmed actor/reason; `upload_mismatch`, a live job and a missing id are refused with no audit row; cleanup leaves nothing.

## Decisions (by the plan; the owner may override in the questions)
- **D1** `railway.ts`: new literals as criterion 1; comments name the `config.py` bound and the OD. `EXTRACTION_ENABLED` unchanged.
- **D2** `apps/api/tests/test_railway_values.py`: extracts the declared literals (`NAME: "value"`) from `railway.ts` with a strict regex (fails if a name it expects isn't found exactly once per service block) and validates each through `Settings(_env_file=None, …)` under `APP_ENV=local`; checks the cost cap ≤ `COST_LIMIT_MAX_USD`, the daily limit within `DAILY_LIMIT_MIN/MAX`, and `LLM_EFFORT` / `LLM_MAX_OUTPUT_TOKENS` against `run.json`. No node needed in the `api` job.
- **D3** Shared tool helpers only where two tools need the same code (hidden prompt + "received N chars", https/`--confirm-host` rule, publishable-key check): a small `tools/_operator.py`, tested once. `check_api_role` / `set_api_role_password` are not refactored (no churn in reviewed tools).
- **D4** Runbook home: `railway.md` §8 holds the single ordered list (pre-merge 8.1, post-merge 8.2); `supabase-project.md` §4c holds the hosted checks it points to; `rerun-document.md` is new. m1.md's 16b paragraph points at §8.2 instead of repeating it.
- **D5** No new ADR (Q-PR16a-13): "PR 16a as built" in ADR 0013 (variables, `STORAGE_BUCKET` correction, deploy order) and a one-line pointer in ADR 0008.

## Probe before coding (local, targeted; `supabase db reset` first)
| # | Check | Why | If it fails |
|---|---|---|---|
| P1 | `cd .railway; pnpm test` evaluates the program with the new literals | D1 | fix the program |
| P2 | As `po_api` on the local stack: `set local role authenticated` + a real user's claims → `private.register_document(…)` returns an `awaiting_upload` row; then that user signs an upload for the path, PUTs bytes, `GET /object/authenticated` → 200, sign download → refused, `POST /documents` (in-process API) → resume → `received` | §4, Q-PR16a-9 | fall back to `postgres` (ask) or a manual step |
| P3 | In the built API image (`docker run`, uid 10001, local only): the M1-PARSE-NET snippet (fork refused under the child's `RLIMIT_NPROC` 0; a non-dumpable parent's `/proc/<pid>/environ` unreadable from a child; `/proc/1/comm`) prints the expected booleans and nothing else | Q-PR16a-10 | rework the snippet before it goes into the runbook |
| P4 | Local storage-api: a signed upload token is a JWT with `exp`/`iat`; a TUS create answers `Upload-Expires` | §4 | lifetime check stays manual |

### Probe results (T1, 2026-12-16, local stack after `supabase db reset`)
- **P1** `cd .railway; pnpm test`: 17/17 green before any change (the new literals are T2's).
- **P2 passed.** As `po_api` with `set_config('role','authenticated')` and the user's own token claims (filtered like `app/db.py` `RLS_CLAIMS`), `private.register_document` returned `awaiting_upload`, `duplicate=false`. The user then signed an upload (200, `{url, token}`), PUT the bytes through the signed URL (200), read the pending object back through `/object/authenticated` (200, same SHA-256), was refused a download signature (400 with `statusCode` 404), and `POST /documents` through the in-process API resumed and confirmed the same id (201 `received`). Q-PR16a-9's `po_api` path works; no `postgres` needed for the storage check.
- **P4 partly.** The signed upload token is a JWT with `exp`/`iat` (claims `exp, iat, owner, scope, upsert, url`); locally `exp − iat` = **7200** (2 h). A TUS create without a matching pending path answered 403 with no `Upload-Expires`, so the TUS expiry stays a manual note (not scripted).
- **P3 passed** in `po-agent-api:ci` with a stand-in worker as PID 1 (`python`, PPid 0) holding a canary variable. The snippet (below; in `railway.md` §8.2 by T10) forks a child that drops to `app` (uid 10001) when started as root, sets `RLIMIT_NPROC` 0 and prints booleans only. With the worker non-dumpable (`isolate._make_parent_undumpable()`): `child_reads_worker_environ=False child_fork_refused=True`, as `app` and as root. Control without the call: `child_reads_worker_environ=True` (the check isn't vacuous). The canary never appeared. Run it only **after** at least one parse on Railway (the worker turns non-dumpable before its first parse child). It emulates the child's `RLIMIT_NPROC`; it does not run the real parse child (no probe parser ships in the image, and 16a adds no production code).

## Files
| File | Change |
|---|---|
| `.railway/railway.ts` | D1 |
| `.railway/railway.test.ts` | criterion 1 tests |
| `apps/api/tests/test_railway_values.py` (new) | D2 |
| `apps/api/tools/_operator.py` (new, if D3 applies) | shared prompt / target guard |
| `apps/api/tools/rerun_document.py` (new) | §5 |
| `apps/api/tools/deployed_smoke.py` (new) | §3 |
| `apps/api/tools/hosted_storage_check.py` (new) | §4 |
| `apps/api/tests/tools/test_rerun_document.py`, `test_rerun_document_integration.py`, `test_deployed_smoke.py`, `test_hosted_storage_check.py`, `test_hosted_storage_check_integration.py`, `test_operator.py` (new) | tests |
| `docs/runbooks/railway.md` | §4a (values before/after the merge), §7 (`worker.process` + `worker.disabled`), new §8 |
| `docs/runbooks/supabase-project.md` | §4c M1 hosted checks; §6 Verify |
| `docs/runbooks/rerun-document.md` (new) | operator re-run |
| `.env.example` | operator-tools block: the three tools take no secret from the environment (comment only) |
| `.claude/settings.json` | deny rules for the three tools (Q-PR16a-12, owner applies) |
| `docs/decisions/0013-…md`, `0008-…md` | D5 |
| `docs/plans/m1.md`, `docs/progress.md` | criterion 7 |

Not touched: any migration, `app/**` (no production code change), `apps/web/**`, `evals/**`, `.github/**`.

## Tests
**`railway.test.ts`** (`node --test`, CI `images` step "Railway IaC tests"):
- worker exact list gains `EXTRACTION_DAILY_COST_LIMIT_USD`, `LLM_EFFORT`, `LLM_MAX_OUTPUT_TOKENS`; api exact list (new test): `APP_ENV`, `DATABASE_CA_CERT`, `DATABASE_URL`, `EXTRACTION_DAILY_LIMIT_PER_ORG`, `LOG_LEVEL`, `SUPABASE_PUBLISHABLE_KEY`, `SUPABASE_URL`, `WEB_ORIGIN`;
- cost cap literal `"5"`, a decimal with `0 < x ≤ 50`, worker only; daily limit `"200"`, an integer 1–1000, api only;
- `LLM_EFFORT` / `LLM_MAX_OUTPUT_TOKENS` equal `run.json` `extraction.effort` / `max_output_tokens` (read like `baselineModels()`);
- no `STORAGE_BUCKET`, `WORKER_LEASE_SECONDS`, `ALLOW_LIVE_LLM`, `LLM_FAKE_SCRIPT`, `ANTHROPIC_*`, `*JWT_SECRET` on any service; api and web never `LLM_*` or `SUPABASE_SECRET_KEY` (extends the existing test);
- `EXTRACTION_ENABLED` still `"false"` (unchanged test).

**pytest** (changed files only locally, plus `tests/evals`): D2; the three tools' unit tests (§3–§5); `test_operator.py`. **Integration** (local stack, `-m integration`, collected by CI `db`): `test_rerun_document_integration.py`, `test_hosted_storage_check_integration.py` (the whole check against local Supabase + the in-process API, all PASS; nothing left behind: objects through the Storage API, rows by org deletion).

No e2e change. No pgTAP change (no migration).

## Mutation checks (`qa`, locally, each against its own test file, reverted at once)
| Area | Mutants |
|---|---|
| IaC | cost cap `"50.01"` / `"0"` / on the api; daily limit `"1001"` / on the worker; `LLM_EFFORT` `"high"`; `STORAGE_BUCKET` added; `ALLOW_LIVE_LLM` added to the worker; `EXTRACTION_ENABLED` `"true"` |
| D2 | regex matching a second block; a literal skipped |
| Re-run | `--confirm-host` check removed; actor bound 201; reason trimmed after the length check; control character accepted; filename printed in the preflight; P0422 mapped to success; no confirmation; isolation not set |
| Smoke | parallel uploads; 120 s → 600 s; `failed` with an unknown code passes; schema validation skipped; duplicate counted as timed; password read from an env var; token printed on an HTTP error; http accepted for a non-local host; `sb_secret_` key accepted |
| Storage check | a refusal check that passes on 200; resume 409 counted as pass; `exp − iat` printed with the token; claims taken from an argument instead of the user's own token |

No SQL or e2e mutants (none changed; owner rule).

## CI changes
**None.** New `.ts` tests run in the existing `images` step; new pytest files are collected by `api` (`uv run pytest -q`) and `db` (`pytest -m integration`). Nothing leaves `ci-ok.needs`, no step is skipped, no `continue-on-error`. If a task finds a CI change necessary, it stops and asks; it is then called out in the PR body.

## Tasks (in order; each ends with its tests passing and its own commit)
| # | Owner | Task | Ends with |
|---|---|---|---|
| T0 | owner | Answer Q-PR16a-1…16 | approved plan |
| T1 | devops + dev | Probes P1–P4; results recorded here | results recorded |
| T2 | devops | `railway.ts` literals + `railway.test.ts` (D1) | `cd .railway; pnpm test` green |
| T3 | dev | `test_railway_values.py` (D2) | it + `tests/evals` green |
| T4 | dev | `tools/_operator.py` (D3) if needed + `test_operator.py` | green + `tests/evals` |
| T5 | dev | `tools/rerun_document.py` + unit tests | `test_rerun_document.py` + `tests/evals` green |
| T6 | dev | Re-run integration test (local stack, `supabase db reset` first) | `test_rerun_document_integration.py` green; nothing left behind |
| T7 | dev | `tools/deployed_smoke.py` + unit tests + fixture-set test | `test_deployed_smoke.py` + `tests/evals` green |
| T8 | dev | `tools/hosted_storage_check.py` + unit tests | `test_hosted_storage_check.py` + `tests/evals` green |
| T9 | dev + qa | Storage-check integration test (local stack, in-process API) | `test_hosted_storage_check_integration.py` green; nothing left behind |
| T10 | devops + chief | Runbooks: `railway.md` §4a/§7/§8, `supabase-project.md` §4c/§6, `rerun-document.md`, the P3-validated `railway ssh` snippet | `test_railway_upload.py`, `test_supabase_config.py` still green (docs only) |
| T11 | chief (owner applies) | `.claude/settings.json` deny rules (Q-PR16a-12) | owner approved the diff |
| T12 | qa | Mutants (above), traceability | each killed or listed equivalent; gaps fixed (`test:` first) |
| T13 | sec | Review (Review gates) | findings fixed or answered |
| T14 | chief | ADR 0013/0008 notes, `m1.md` (16a as built, owner action 5, 16b paragraph → §8.2), `progress.md` (PR 16a entry; M1-DEPLOY-COST-LIMIT closed; M1-DEPLOY-VARS 16a part) | — |
| T15 | chief | PR → `m1/engine`; body: "no CI change", the owner checklist, probe results, mutant table; `gh pr view` before every push | `ci-ok` fully green; **owner merges** |

## Traceability
| Requirement | Task | Tests / evidence |
|---|---|---|
| ADR 0013 variables, safe defaults (m1.md 16a) | T2, T3 | `railway.test.ts`, `test_railway_values.py` |
| M1-DEPLOY-COST-LIMIT | T2 | worker cap test |
| M1-DEPLOY-VARS (16a part: declared + runbook) | T2, T10 | api list test; §8.1 |
| Restart-loop / exec check placement (PR 11) | T10 | §8.1 pre-check, §8.2 step 1 |
| Signed-upload lifetime (PR 10 `sec` L-1) | T8, T9 | storage-check tests; 16b evidence |
| M1-STORAGE-DRIFT, M1-PARSES-HOSTED, R9 | T8, T9, T10 | storage-check tests; §4c |
| M1-PARSE-NET smoke | T1 (P3), T10 | P3 result; §8.2 |
| Acceptance criterion 1 (tooling) | T7 | `test_deployed_smoke.py`; 16b evidence |
| Operator re-run (ADR 0014, M3-RERUN M1 part) | T5, T6, T10 | re-run tests; runbook |
| Model condition = baseline (16b checklist) | T2 | models + effort + max tokens tests |

## Local runs (memory-limited machine; CI decides the rest)
Changed test files only, plus `tests/evals`. **Never** the full `uv run pytest`, never the full evals, never SQL mutants. A local timeout is inconclusive.
```powershell
supabase start -x realtime,imgproxy,postgres-meta,studio,edge-runtime,logflare,vector,supavisor
supabase db reset
cd C:\dev\po-agent\.railway; pnpm test
cd C:\dev\po-agent\apps\api
uv run pytest tests/test_railway_values.py tests/tools/test_operator.py tests/tools/test_rerun_document.py tests/tools/test_deployed_smoke.py tests/tools/test_hosted_storage_check.py tests/evals -q
# integration (local stack only; set INTEGRATION_* in the shell as in ci.yml `db`):
uv run pytest -m integration tests/tools/test_rerun_document_integration.py tests/tools/test_hosted_storage_check_integration.py -q -rs
uv run ruff check .; uv run ruff format --check .; uv run mypy app tools evals
```

## Owner rules (apply to every task)
- Small parts, **a commit after each task** (commit message through `-F <scratchpad file>`; check `git log -1` before pushing).
- Local checks: only the changed test files **plus `tests/evals`**. Never the full pytest, never the full evals, never SQL mutants.
- **Every local Supabase start begins with `supabase db reset`.**
- **Push only with `git push origin feature/m1-deploy-prep`**; `gh pr view` before each push.
- **Any change on Railway or `po-agent-dev`, and any live Claude call, only with the owner's approval and done by the owner.** Agents never run the three new tools against a hosted target (and can't run the Railway CLI: denied).
- **No secrets in chat.** Secrets are entered by the owner in dashboards or hidden prompts; read-backs are by name and length.
- **Agents never merge.**
- `sec` reviews the diff (secrets, deploy, tools); `qa` reviews the tests.
- CI: no change planned; any needed change stops the task and is called out (CLAUDE.md "never weaken CI").

## Review gates
- **`sec`** (mandatory: secrets, deploy, operator tools), check:
  - `railway.ts`: no secret literal; the caps on the right service; nothing that turns extraction on; P4 guard unchanged;
  - the three tools: secrets only through hidden prompts, never argv/env/logs/exception text; https + `--confirm-host`; the `postgres` / `po_api` strings validated and never echoed; `trust_env=False`, no redirects; the storage check acts only with the user's own claims; nothing of a document printed; bounded waits;
  - the runbooks: no step asks for a secret in chat or `$env:`; the `railway ssh` snippet runs no `env`/`printenv`/`environ` dump of the worker; the variable read-back prints names and lengths only;
  - the pre-merge order can't leave the api without its variables or the worker in a crash loop unnoticed.
- **`qa`** (T12): mutants, traceability, that each integration test cleans up.
- **`devops`**: the runbook order against `migrate.yml` and Railway's gate.
- Before the final `m1/engine → dev`: `sec` + `qa` on the whole M1 diff (unchanged).

## Risks
- **R1 The worker restart-loops at the merge** (exit 3, Railway runs the start command under a shell). Mitigation: the pre-merge `railway ssh` check (§8.1); right after the merge, the worker log must show `worker.process` + `worker.disabled`. If it loops: emergency stop for the worker (Settings → Source → Disconnect) and a start-command fix PR into `dev` before anything else (m1.md, owner 2026-12-09). Extraction is off, so no document is affected.
- **R2 Railway's gate on `migrate`** never observed for a migration commit (§2). Low impact if it doesn't wait.
- **R3 A migration fails on hosted** (storage buckets/policies, role creation, advisors differ from local). `supabase db push` applies migration by migration, so earlier ones stay; `migrate` is red, so Railway deploys nothing; the old code keeps running on an expanded schema (all M1 migrations are additive). Fix forward with a new migration into `dev`; then "Deploy latest commit" if the fix touches no watched path (runbook §6).
- **R4 `config apply` from a stale checkout** (before the merge, or from an old `dev`) deletes the api's two hand-set variables; the next api deploy then fails its health check. Mitigation: the rule in §8.1, and the plan's line list in §8.2.
- **R5 `preserve()` for variables that don't exist yet** (PR 11 R4): plan display unknown; read before apply.
- **R6 The `/upload` Origin check behind Railway's edge** (ADR 0018 relies on `x-forwarded-host` / `x-forwarded-proto`): if Railway sets them differently, every browser upload is 403. The smoke script calls the API directly and can't see it; 16b adds one manual browser upload (§8.2).
- **R7 Railway's proxy limits for a 20 MiB, two-hop upload** (body size, idle timeouts): unverified; the smoke files are small. A 20 MiB browser upload is an optional 16b step.
- **R8 Cost:** the smoke and the storage check make about 7–9 live calls on the worker (estimate ≤ $0.50); org cap $5/day; the Anthropic workspace limit is the backstop.
- **R9 `railway ssh` sessions carry the service's variables** (secrets) in their environment. The runbook gives fixed commands only and forbids `env`, `printenv`, `set`, `cat /proc/*/environ`; the owner exits right after.
- **R10 More tools holding admin connection strings** (`postgres` for the re-run, `po_api` for the storage check). Mitigation: hidden prompts, never stored, `--confirm-host`, deny rules for agents, the narrowest role that works (Q-PR16a-9).
- **R11 Re-running the smoke in the same org** returns duplicates (Q10): no timing. Mitigation: a fresh org per run (5 per creator).

## Found in the code (differs from m1.md / ADRs / the ask)
- **F1 `STORAGE_BUCKET` is not a setting.** m1.md owner action 5, ADR 0013 "Plain variables" and the ask list it for worker and api, but Q-PR13-7 made it the constant `app/storage.py` `STORAGE_BUCKET = "documents"` (pinned to the migrations), `Settings` has no field and `.env.example` says so. Declaring it would be a dead variable. 16a doesn't declare it and corrects the docs (Q-PR16a-1).
- **F2 The merge applies the migrations.** `migrate.yml` applies on every push to `dev` that touches migrations; m1.md's 16b text lists "`migrate` dry run → apply" as owner steps *after* the merge, and the Integration-branch section already says "Merge = migrate + deploy". 16a's runbook makes the pre-merge review of the pending migration list the owner's approval (Q-PR16a-5).
- **F3 The exec check meets Railway at the merge, not at 16b's apply.** m1.md puts the restart-loop check "after the first deploy to `dev`" inside 16b's order (after apply and the `DATABASE_URL` change); the merge's autodeploy is already the first M1 worker deploy, with the fail-closed check and the unchanged start command.
- **F4 The api's two variables must exist before the merge.** M1-DEPLOY-VARS says so; m1.md's 16b paragraph has the owner set the api's `SUPABASE_PUBLISHABLE_KEY` after `config apply`, and `railway.md` §4a says "Nothing is set before 16b". Both are corrected.
- **F5 `railway.md` §7 checks for `worker.started`**, which the M1 worker logs only with extraction on; after the merge the expected lines are `worker.process` and `worker.disabled`.
- **F6 `EXTRACTION_ENABLED=true` needs a PR.** m1.md owner action 5 and the 16b paragraph read as if the value were set in Railway; `railway.ts` is the source and `apply` would revert a dashboard edit, and `railway.test.ts` pins `"false"`. 16b flips the literal and its test in its own PR, then plan → apply (Q-PR16a-16).
- **F7 No public way to create a pending document on hosted**, which both the M1-STORAGE-DRIFT check ("own pending GET → 200") and the signed-upload lifetime check ("sign an upload for a throwaway pending row") need (§4, Q-PR16a-9).
- **F8 ADR 0013 "Secrets and variables per service"** says IaC can't assert that the model ids equal `baseline.json`'s; PR 11 made it a test. Noted in "PR 16a as built".
- **F9 `admin_rerun_document` can't follow `add_member`'s pattern.** `add_member` calls a `public` RPC with the secret key; the re-run function is in `private` with no EXECUTE for `service_role`, so the tool connects as `postgres` (the `set_api_role_password` pattern).

## Questions for the owner (recommendation first)
1. **Q-PR16a-1 `STORAGE_BUCKET` (F1).** *Recommend:* don't declare it; correct ADR 0013 ("PR 16a as built") and m1.md owner action 5. Alternative: declare it anyway (dead variable, misleading).
2. **Q-PR16a-2 Values equal to a code default.** *Recommend:* declare `LLM_EFFORT="medium"` and `LLM_MAX_OUTPUT_TOKENS="16000"` on the worker, pinned by test to `evals/recordings/run.json` (the eval condition), and **not** `WORKER_LEASE_SECONDS` (derived floor, validated in code; a pinned 1500 would break the start the day `LLM_TIMEOUT_SECONDS` grows). Alternative: also declare the lease `"1500"`; or declare only `LLM_EFFORT` (ADR 0013's list).
3. **Q-PR16a-3 Cap values.** *Recommend:* `EXTRACTION_DAILY_COST_LIMIT_USD="5"` (OD14 "about $5") and `EXTRACTION_DAILY_LIMIT_PER_ORG="200"` (OD14).
4. **Q-PR16a-4 How the api's two variables exist at the merge.** *Recommend:* the owner sets both by hand in the dashboard **before** the merge (same values as 16a's IaC: `SUPABASE_PUBLISHABLE_KEY` = the project's publishable key, `EXTRACTION_DAILY_LIMIT_PER_ORG` = `200`), deploys that change on the old code, and runs no `config apply` until after the merge; the post-merge apply from `dev` adopts them. Alternatives: (b) accept one failed api deploy and set them right after the merge (the old api keeps serving thanks to the health check; uploads unavailable until then); (c) `config apply` from `m1/engine` before the merge (breaks runbook §6's "apply only from `dev`"; not recommended).
5. **Q-PR16a-5 Approving the migrations (F2).** *Recommend:* the merge is the approval. Before merging, the owner (1) runs `migrate` by hand on `dev` with apply unticked (checks the secret, connectivity, a non-paused project: "Pending migrations: 0") and (2) reads the list of migration files the merge adds (`git diff --name-only origin/dev...origin/m1/engine -- supabase/migrations`), shown in the final PR body. Alternative: make `migrate` dispatch-only for this merge (a CI change; not recommended).
6. **Q-PR16a-6 Smoke language and path.** *Recommend:* Python `tools/deployed_smoke.py`, calling the deployed API directly with the member's own JWT (the same API the web's `/upload` calls), plus **one manual browser upload** through the deployed web in 16b for the ADR 0018 path. Alternative: a Playwright spec through the web (needs the password in an environment variable or file; the runbooks forbid that).
7. **Q-PR16a-7 Smoke fixtures and duplicates.** *Recommend:* the six cases in §3; a fresh org for each smoke run ("Smoke A", then "Smoke A2"…; 5 per creator); a duplicate fails the run unless `--allow-duplicates` (reported `not timed`).
8. **Q-PR16a-8 A `failed` result.** *Recommend:* passes criterion 1 when the code is known, with a `WARN` line the owner must look at (a synthetic case shouldn't fail). Alternative: fail the run on any `failed`.
9. **Q-PR16a-9 The pending row for M1-STORAGE-DRIFT and the lifetime check (F7).** *Recommend:* `tools/hosted_storage_check.py` creates it over the **`po_api`** connection with the user's own token claims (exactly the API's path; no power beyond it), then runs the resume through the real API. Alternatives: the `postgres` string (stronger secret); or a manual SQL-editor step (error-prone; editor snippets are saved).
10. **Q-PR16a-10 M1-PARSE-NET smoke.** *Recommend:* no production code; a fixed `railway ssh` snippet in the runbook, validated in the local image first (P3), run after at least one parse on Railway; the same `railway ssh` gives the pre-merge `/proc/1/comm` check. Fallback if `railway ssh` isn't available: a later PR adds a one-time sandbox self-check at worker start (logs booleans, fails closed).
11. **Q-PR16a-11 Re-run tool shape.** *Recommend* as §5: `postgres` over the pooler (hidden prompt), `--confirm-host`, preflight of status / error code / org id only, `y/N`, READ COMMITTED, fixed messages, local bounds plus no control characters. **Approved with the owner addition:** dev project only (`ynscpsuhflxyklsfhdei`), even with `--confirm-host`; never prints or logs the password or the full URL; tested (§5).
12. **Q-PR16a-12 Agent deny rules.** *Recommend:* add `Bash`/`PowerShell` deny rules for `*tools.deployed_smoke*`, `*tools.hosted_storage_check*`, `*tools.rerun_document*` to `.claude/settings.json`, as PR 8 did for live evals (unit tests still run through pytest). The owner reviews and applies that diff.
13. **Q-PR16a-13 ADR.** *Recommend:* no new ADR; "PR 16a as built" in ADR 0013 and a pointer in ADR 0008. Alternative: ADR 0019 "M1 deploy order and operator tools".
14. **Q-PR16a-14 Order with `fix/baseline-exact`.** *Recommend:* as m1.md (16a first); they are independent and can swap if 16a waits on answers.
15. **Q-PR16a-15 Runbook layout (D4).** *Recommend:* one ordered list in `railway.md` §8 (8.1 before the merge, 8.2 after), hosted checks in `supabase-project.md` §4c, `rerun-document.md` new; m1.md points at §8.2.
16. **Q-PR16a-16 Turning extraction on in 16b (F6).** *Recommend:* 16b's PR flips `EXTRACTION_ENABLED` to `"true"` in `railway.ts` and its test, the owner merges it (`.railway/` matches no watch pattern, so nothing deploys), then plan → apply from `dev`. Never a dashboard edit.

## Owner checklist: Railway and cloud Supabase before the `m1/engine → dev` merge
Do these in order, yourself. Nothing here is a secret in chat. "Verify" reads names, lengths or public values only. Steps marked **unverified** depend on behaviour this repo can't prove.

0. **Repo state** (GitHub): PR 16a, `fix/baseline-exact` and the sync `dev → m1/engine` (merge commit) are merged; whole-diff `sec` + `qa` done; the final PR `m1/engine → dev` is fully green (`ci-ok`, `evals` included). *Why:* m1.md "Before opening the final PR". *Verify:* the PR's checks page.
1. **Supabase project is awake.** *Where:* supabase.com → `po-agent-dev` (`ynscpsuhflxyklsfhdei`) home. *What:* if it shows "Paused", restore it and wait until it is healthy. *Why:* the merge's push runs `migrate`, which applies the M1 migrations; a paused project fails it, and Railway then deploys nothing (`checkSuites`). *Verify:* project status active; Database → Connections reachable.
2. **`migrate` works today (dry run).** *Where:* GitHub → Actions → **migrate** → Run workflow, branch `dev`, **apply unticked**. *What:* one dry run. *Why:* proves `SUPABASE_DB_URL` (environment `dev`) still works and the histories match before the merge applies for real. *Verify:* green, log line `Pending migrations: 0`, "Target: dev (ynscpsuhflxyklsfhdei), apply=false".
3. **Read what the merge will apply.** *Where:* your terminal, repo root. *What:* `git fetch origin; git diff --name-only origin/dev...origin/m1/engine -- supabase/migrations` (the same list is in the final PR body). *Why:* `migrate` applies on the merge's push, without another approval (Q-PR16a-5). *Verify:* the list equals the PR body's; only new files, none of `dev`'s existing migrations changed.
4. **No PR environments.** *Where:* Railway → project `po-agent` → Settings → Environments. *What:* "PR Environments" and "Bot PR Environments" both **off**. *Why:* the final PR is `m1/engine → dev`; a PR environment would copy `dev`'s variables and deploy unreviewed code (runbook §1.5). *Verify:* both toggles off; only the `dev` environment exists.
5. **Railway CLI ready** (needed right after the merge). *Where:* your terminal. *What:* `railway --version` (≥ 5.42.1), `railway whoami`, `cd C:\dev\po-agent\.railway; pnpm install --frozen-lockfile`; on Windows set `$env:_` to the real `railway.exe` for the IaC SDK (runbook §5 note). *Why:* §8.2 starts with `config plan` from `dev`. *Verify:* version printed, your account shown.
6. **api: `SUPABASE_PUBLISHABLE_KEY`.** *Where:* Railway → `dev` → service **api** → Variables → New variable. *What:* name `SUPABASE_PUBLISHABLE_KEY`, value = `po-agent-dev`'s publishable key (Supabase → Project Settings → API Keys → Publishable key, `sb_publishable_…`; the same value as web's `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY`). **Never** the `sb_secret_` key. *Why:* the M1 api refuses to start outside local without it (`app/main.py` `require_api_settings`; M1-DEPLOY-VARS; OD9); a secret key here would make it refuse too (`secret_guard`, api refuses admin keys on dev). *Verify:* the name is listed; the value starts with `sb_publishable_` and has the same length as web's.
7. **api: `EXTRACTION_DAILY_LIMIT_PER_ORG`.** *Where:* same page. *What:* name `EXTRACTION_DAILY_LIMIT_PER_ORG`, value `200`. *Why:* same refusal (`API_REQUIRED_OUTSIDE_LOCAL`); OD14; equals 16a's IaC literal, so the post-merge apply has nothing to change. *Verify:* value `200`.
8. **Deploy that variable change on the old code.** *Where:* Railway → api → the staged-changes banner → Deploy. *What:* let the api redeploy (old code ignores the two new variables). *Why:* whether staged-but-undeployed variables are picked up by the merge's autodeploy is **unverified**; deploying now removes the doubt. *Verify:* the new api deployment is SUCCESS; `https://<api-domain>/health` → `{"status":"ok"}`, `/docs` → 404.
9. **From now until the merge: no `railway config apply`.** *Why:* `dev`'s current `railway.ts` doesn't declare the api's two new variables, so an apply would delete them (runbook Notes; F4). *Verify:* nothing to check; a rule.
10. **Read back the api's and worker's variable names.** *Where:* Railway dashboard (or, in your own terminal, names and lengths only: `railway variables --service api --environment dev --json | ConvertFrom-Json | ForEach-Object { $_.PSObject.Properties | ForEach-Object { "$($_.Name) $($_.Value.Length)" } }`, same for `worker`; the JSON shape is **unverified**, check the first run prints names, not values). *What/expected:* api has `APP_ENV`, `LOG_LEVEL`, `DATABASE_URL`, `DATABASE_CA_CERT`, `SUPABASE_URL`, `WEB_ORIGIN`, `SUPABASE_PUBLISHABLE_KEY`, `EXTRACTION_DAILY_LIMIT_PER_ORG` (plus Railway's own `RAILWAY_*`), and **no** `SUPABASE_SECRET_KEY` or `*JWT_SECRET`. The worker has `APP_ENV`, `LOG_LEVEL`, `DATABASE_URL` (still the reference to the api's), `DATABASE_CA_CERT` (reference), `SUPABASE_URL`, `WEB_ORIGIN`, and **no** `EXTRACTION_ENABLED` (or `false`). *Why:* the M1 worker needs those four outside local (`REQUIRED_OUTSIDE_LOCAL`), and with `EXTRACTION_ENABLED` unset it logs `worker.disabled` and never connects (verified in `app/worker/__main__.py`, `app/db.py`); `true` would exit 7 in a loop. *Verify:* as listed.
11. **Pre-check that the worker is exec'ed** (de-risks R1). *Where:* your terminal. *What:* `railway ssh --service worker --environment dev`, then only `cat /proc/1/comm`, then `exit`. **Never** run `env`, `printenv`, `set` or read any `environ` in that session: it carries the service's variables. *Why:* the M1 worker refuses a shell parent at startup (`app/worker/process.py`, exit 3, fail closed) and the start command is the same as today's. *Verify:* it prints `python` (PID 1 is Python). If it prints `sh`/`bash`/`dash`: **don't merge**; a start-command fix comes first. `railway ssh` availability on this plan/CLI is **unverified**; if it's unavailable, note it and rely on §8.2 step 1 right after the merge.
12. **Read-only hosted check (optional now, required in 16b).** *Where:* Supabase → `po-agent-dev` → Project Settings → Data API. *What:* exposed schemas are `public` (and `graphql_public`) only, **not** `private`. *Why:* the definer functions live in `private` (`sec` L4, ADR 0013). *Verify:* the list.
13. **Accounts for 16b** (any time before 16b). *Where:* Supabase → Authentication → Users → Invite user, then the deployed web. *What:* invite a second address of yours (user B), set its password, create org "Smoke B"; with your own account create a fresh org "Smoke A" (cap: 5 orgs per creator). *Why:* R9 needs two users in two orgs; the smoke needs a fresh org (Q-PR16a-7). *Verify:* both orgs visible in `/app` for their users.
14. **Merge** the final PR (you only). *Then* go straight to "Right after the merge".

Not needed before the merge (16b): the `po_worker` password (the role doesn't exist on hosted until `migrate` runs), the worker's `DATABASE_URL`, `SUPABASE_SECRET_KEY`, `LLM_API_KEY` (create the new dedicated key in the dev workspace and check its monthly spend limit before 16b), `EXTRACTION_ENABLED=true`.

## Right after the merge (16b), in order (details: `railway.md` §8.2, `supabase-project.md` §4b/§4c)
1. **Watch the merge commit:** `migrate` green (apply, histories match, advisors no error); api, worker and web deployments WAITING during CI and `migrate`, then SUCCESS (record whether they waited for `migrate`: R2). api `/health` ok, `/docs` 404, no `startup.refused` in its log; web `/healthz` ok; **worker log shows `worker.process` with no shell parent, then `worker.disabled`, and no restarts** (no `worker.not_exec`). A loop → emergency stop for the worker and a start-command fix PR first (R1).
2. `po_worker` password: `set_api_role_password --role po_worker --generate` (§4b.1).
3. `git pull` on `dev` → `railway config plan` from `.railway` → read every line (expected: worker gains the cost cap, effort, max tokens; `preserve()` lines for the two worker keys; the known display-only diff; nothing removed) → approve → `apply`.
4. **Right after apply:** worker `DATABASE_URL` = the `po_worker` string; the worker redeploys and still logs `worker.process` + `worker.disabled`.
5. Worker `SUPABASE_SECRET_KEY` (dev only, P4) and `LLM_API_KEY` (new dedicated key); read back by name and length.
6. `check_api_role --role po_worker` all PASS (§4b.3).
7. Hosted checks with extraction off (§4c): `parses` / `documents` bucket rows and policies (SQL editor, read-only); `private` not exposed; `hosted_storage_check` (R9 cross-org, member refusals, M1-STORAGE-DRIFT resume, signed-upload lifetime = 7200 s; if not, revisit the 45-minute / 3-hour rules **before** the smoke).
8. Checklist: worker `LLM_EXTRACTION_MODEL` / `LLM_MAPPING_MODEL` / `LLM_EFFORT` / `LLM_MAX_OUTPUT_TOKENS` equal `baseline.json` / `run.json` (read in the dashboard).
9. 16b PR flips `EXTRACTION_ENABLED` to `"true"` → owner merges → plan → apply; worker logs `worker.started`, no `worker.config_missing` / `wrong_db_user` / `live_llm_refused`. Then wait until the storage check's "Smoke B" document is processed (one live call) before the smoke.
10. `deployed_smoke` in "Smoke A": six types, each final within 120 s, schema valid (acceptance criterion 1); one manual browser upload through the deployed web (ADR 0018 path, R6).
11. `hosted_storage_check --parses-document` on the storage check's "Smoke B" document, after a read-only check that its parse record exists (M1-PARSES-HOSTED; `supabase-project.md` §4c step 4); M1-PARSE-NET `railway ssh` snippet (no fork, no `/proc/<pid>/environ`, PID 1 Python).
12. Evidence in `progress.md`; close M1-DEPLOY-VARS, M1-STORAGE-DRIFT, M1-PARSES-HOSTED, the M1-PARSE-NET smoke part, R9; **M1 closed** (OD2). Then M1-EXEC-ALLOW can use the observed parent.
