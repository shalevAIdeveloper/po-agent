# 0013 — Worker identity, job queue and storage access

## Context
Phase B of M1 (PR 10–16, `docs/plans/m1.md`) turns the worker from a no-op into the extraction pipeline:
- claim a job;
- download the original from Supabase Storage;
- parse it in the isolated child (ADR 0012);
- call the LLM through `LLMClient` (ADR 0011);
- store the result (ADR 0014).

As of `m1/engine` @ `8b6f1ba` (checked 2026-12-07):
- `app/worker/__init__.py` runs a no-op `tick`.
- `.railway/railway.ts` gives the `worker` service `DATABASE_URL: api.env.DATABASE_URL`, so it would log in as `po_api`. It has no Supabase or LLM key, and `replicas: { [REGION]: 1 }`.
- ADR 0004 still says "the worker uses `service_role`".
- ADR 0008 says "the worker's own role comes with M1".
- The migrations have `po_api` (NOINHERIT, member of `authenticated` with `SET` only, 8 s / 15 s timeouts) and the helpers `private.is_org_member` / `private.has_org_role`. There is no queue and no bucket.

Inputs to this ADR:
- **Q13 (2026-11-14):** a dedicated restricted `po_worker` role instead of `service_role`, the Supabase secret key on the worker only, and the API uploading with the caller's token.
- **SPEC §7:** a Postgres queue with `FOR UPDATE SKIP LOCKED`.
- **ADR 0003:** no external I/O inside a transaction (15 s idle-in-transaction timeout).
- **ADR 0011:** one LLM call is bounded by `LLM_TIMEOUT_SECONDS` + 60 s. `llm_timeout` is not transient.
- **ADR 0012:** parse in a child with a 60 s timeout and a CPU backstop of timeout + 15 s. The worker must be `exec`ed and non-dumpable.
- **Follow-ups:** D11, A20, M1-COST, M1-PARSE-LOAD, M1-PARSE-NET.
- **Owner decisions of 2026-12-07** (`docs/plans/m1.md`): OD5, OD6 (pilot gate P4), OD8, OD9, OD10, OD13 (the stored parse), OD14, OD15, OD16, OD20 (upload order), OD21 (no storage SELECT), OD22 (status triggers), OD24 (pilot gate P5), OD25.
- The `sec` and `qa` reviews of this ADR (2026-12-07) are folded in.

## Decision

### Database role `po_worker` (PR 11)
- **A login role** `po_worker`: `LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOREPLICATION`, created idempotently like `po_api`. It is **not a member of any role**: not `authenticated`, `anon`, `service_role` or `po_api`.
  - Role-level `statement_timeout = '8s'` and `idle_in_transaction_session_timeout = '15s'`, as for `po_api`.
  - No password in the migration. Locally `supabase/roles.sql` sets one. Hosted, the owner sets it out of band with `tools/set_api_role_password --role po_worker --generate` (only a SCRAM verifier is sent; A2).
  - Supavisor addresses it as `po_worker.<project-ref>`. TLS is verify-full with the same CA as the API (ADR 0008).
- **Explicit grants, column lists only** (ADR 0004). The tables are ADR 0014's. PR 10 creates the tables before the role exists, so PR 11 adds these grants.

  | Object | `po_worker` may |
  |---|---|
  | `public.jobs` | SELECT (`id`, `org_id`, `document_id`, `type`, `status`, `attempts`, `max_attempts`, `run_after`, `locked_at`, `locked_by`, `lock_token`, `last_error`); UPDATE (`status`, `attempts`, `run_after`, `last_error`, `updated_at`). **Not** `lock_token`, `locked_by` or `locked_at`: only `claim_job` sets them |
  | `public.documents` | SELECT (`id`, `org_id`, `source`, `storage_path`, `mime`, `sha256`, `size_bytes`, `page_count`, `status`, `error_code`): **not** `original_filename` or `sender_email`; UPDATE (`status`, `error_code`, `page_count`, `updated_at`) |
  | `public.extractions` | SELECT; INSERT; UPDATE only of the result columns listed in ADR 0014. Never `id`, `org_id`, `document_id`, `job_id`, `parse_path` or `created_at` |
  | `public.llm_calls` | INSERT (including the `fenced` flag, ADR 0014); SELECT (idempotency and the spend sum) |
  | `private.claim_job(text, integer)` | EXECUTE; USAGE on schema `private` |
  | anything else in `public` or `private` (`organizations`, `memberships`, `private.admin_*`, `register_document`, `confirm_upload`, the helpers) | **nothing** |

  No DELETE and no TRUNCATE anywhere.
- **PR 11 guards** (pgTAP): `po_worker` can EXECUTE exactly `private.claim_job` and no other function in `public` or `private`. The schema-wide checks of `00_security_guards.test.sql` cover `po_worker` as they cover the API roles. This closes the worker part of A20: the worker's database access no longer goes through `service_role`.

### Org scoping per transaction (OD5)
- **What it is for:** `po_worker` is **cross-tenant by design**. It works for every org, and it can set any org id. So the per-transaction org setting **guards against a forgotten filter in our code, not against a compromised worker**. A compromised worker with its credentials can read and write every org's documents, extractions, jobs and calls. Its limits are the grants above, which keep it away from orgs, memberships and admin tables.
- **One helper sets it:** every worker transaction that touches tenant rows starts with one Python helper. It runs `select pg_catalog.set_config('po.worker_org_id', $1, true)` (transaction-local: the third argument is `true`) with the job's `org_id`.
  - It is the only place that sets it.
  - A test checks that it is transaction-local: after commit, a new transaction on the same connection sees it unset.
  - The helper is Python, not a SQL function, so `po_worker`'s EXECUTE stays exactly `claim_job`.
- **Every policy `to po_worker`**, on `jobs`, `documents`, `extractions` and `llm_calls`, is written with both clauses (`USING` and `WITH CHECK`): `org_id = nullif(pg_catalog.current_setting('po.worker_org_id', true), '')::uuid`.
  - Unset (null or empty) matches nothing.
  - The worker's SQL also filters by `org_id` explicitly (SPEC principle 5).
- **pgTAP guard (PR 11):** no policy whose roles are not exactly `{po_worker}` mentions `po.worker_org_id` in its `USING` or `WITH CHECK`. The setting carries no authority for any client role, and `po_api` never sets it.
- **Only the claim reads across orgs.** `private.claim_job(p_worker text, p_lease_seconds integer)`:
  - `SECURITY DEFINER`, owned by `postgres`, `set search_path = ''`, schema-qualified names;
  - revoke list identical to `private.register_document`'s (ADR 0014): `REVOKE ALL … FROM PUBLIC, anon, authenticated, service_role, po_api`, then `GRANT EXECUTE … TO po_worker` only;
  - `p_worker` must match `^[a-z0-9-]{1,64}$`. The worker builds it **once per process** as `<host>-<pid>-<random>` (lower-cased), so two processes never share an id;
  - `p_lease_seconds` is clamped inside to at least 1500 and at most 7200, so a caller can't shorten the lease below 25 min. `Settings` also refuses `WORKER_LEASE_SECONDS < 1500`;
  - returns at most one row: `job_id`, `org_id`, `document_id`, `type`, `lock_token` (the fencing token, below);
  - **the SQL function lands in PR 11** (with the role and its pgTAP). PR 12 builds the Python queue on top of it.

### Job queue (PR 12)
- **`claim_job` in one short transaction:**
  1. **Sweep exhausted jobs.** Up to 10 jobs that are `running`, whose lease expired, and whose `attempts >= max_attempts`, `order by locked_at for update skip locked`. For each:
     - set the job `failed` with `last_error = 'lease_expired'`;
     - set its document `failed` with `error_code = 'lease_expired'`, also when the document never got past `received`;
     - set its `running` extraction, if any, `failed` with that code.

     `claim_job` is the actor for these transitions (ADR 0014). PR 11 tests: a swept job whose document was still `received` ends `failed` / `lease_expired`; a sweep of 10 rows plus the claim fits in the 8 s `statement_timeout`.
  2. **Claim** one job where `(status = 'queued' and run_after <= now() and attempts < max_attempts) or (status = 'running' and locked_at < now() - lease and attempts < max_attempts)`, `order by run_after, created_at for update skip locked limit 1`. Set `status = 'running'` (a reclaim is `running → running`), `locked_at = now()`, `locked_by = p_worker`, `attempts = attempts + 1` and **`lock_token = gen_random_uuid()`**. On a reclaim, the same transaction marks the stale run's `running` extraction `failed` with `lease_expired` (the worker may never write that code, ADR 0014).
  3. Return it, or no row.
  4. Commit.

  Download, parse and LLM calls run **outside any transaction** (ADR 0003).
- **Fencing (`sec` M3, N6; `qa` N2):** the run's token is **`jobs.lock_token`**, a new `gen_random_uuid()` on every claim. `po_worker` can't update it; `attempts` only counts.
  - Every worker UPDATE on `jobs` carries `where id = :job and locked_by = :me and lock_token = :token and status = 'running'`.
  - Every worker transaction that writes **status or results** (`documents`, `extractions`, the job) first runs `select 1 from public.jobs where id = :job and locked_by = :me and lock_token = :token and status = 'running' for update`.
  - **Zero rows → the run is stale.** Another run reclaimed it, or the job was swept. The stale run makes no further call and writes no status or result, and logs `worker.fenced` with ids only.
  - **The one write a stale run still makes** (`sec` N2): the `llm_calls` row of a call that had already returned, because that call was paid. The row is scoped by `po.worker_org_id`, references the stale run's own extraction, and carries `fenced = true` (ADR 0014). It counts in the spend sum.
  - Tests:
    - PR 12: run A claims; the lease expires; run B reclaims; B is requeued as configuration; run C claims. `attempts` is then back at A's value (the configuration requeue gives the attempt back), yet **A's write updates 0 rows**. That is why `attempts` can't be the token.
    - PR 14: a stale run makes no call after losing the fence, and its last paid call is stored and counted.
- **Lease = 25 min** (`WORKER_LEASE_SECONDS`, default 1500, OD10).
  - One job can be: parse (60 s + 15 s CPU backstop) + two sequential LLM calls (the schema retry). Each call is bounded by `LLM_TIMEOUT_SECONDS` + 60 s, ≈ 23 min with the defaults.
  - **`Settings` refuses `WORKER_LEASE_SECONDS < PARSE_TIMEOUT_SECONDS + 15 + 2 × (LLM_TIMEOUT_SECONDS + 60) + 60`**. With the maximum `LLM_TIMEOUT_SECONDS` (900) that is 2055 s, so the lease must be raised with it. `claim_job` gets the value as `p_lease_seconds` and clamps it to 1500…7200.
  - No heartbeat in M1. A crashed worker's job waits up to the lease before it is claimed again.
- **Attempts and backoff:**
  - `max_attempts = 3`.
  - A transient error sets `status = 'queued'` and `run_after = now() + 30 s × 4^(attempts − 1) × U(0.8, 1.2)` (30 s, then 120 s, ±20 %), in one fenced UPDATE. The third transient failure is final.
  - A seeded-RNG test pins the delays.
  - `last_error` is a **stable code only**, never text.
- **Error classes (OD15, review fixes):**

  | Class | Codes | Effect |
  |---|---|---|
  | transient | `llm_rate_limited`, `llm_unavailable`, `db_unavailable` (DB serialization, deadlock, timeout or connection errors), `storage_unavailable` (storage 5xx or connection errors) | requeue with backoff (counts the attempt). After the 3rd, the document is `failed` with **the last transient code** as `error_code` |
  | final | `llm_timeout` (may be billed, ADR 0011), `llm_refusal`, `llm_truncated`, `schema_validation_failed`, `llm_bad_request`, `llm_provider_error`, every parse code (ADR 0012), `source_mismatch`, `source_missing` (any storage 4xx), `lease_expired`, `internal_error` (any other exception, logged by class name only) | document `failed` with the code; never re-run |
  | configuration | `llm_auth`, `llm_config` | nothing was billed. One fenced UPDATE sets `status = 'queued'`, `run_after = now() + 15 min` and **`attempts = attempts - 1`**, so it doesn't count. `worker.config_error` log (code only) |
  | deferred | `spend_limit_reached` (the org's daily spend cap, ADR 0014) | nothing is called. The same fenced UPDATE with `attempts = attempts - 1` and `run_after` = next UTC midnight. The document stays `extracting` with `error_code = spend_limit_reached`, cleared when the next run starts (ADR 0014) |

  Test: 5 configuration requeues in a row leave `attempts` at 0. (`upload_mismatch` is not a worker code: `confirm_upload` sets it before any job exists, ADR 0014.)
- **A run that ends without a result** fails its extraction (if one exists) with the run's code, whatever the class, in the same fenced transaction as the job update (ADR 0014).
- `messages.py` (ADR 0012) gets a fixed user sentence for every code above, the transient ones included (PR 14).
- **Idempotent:** before any paid call, a run whose document already has a `succeeded` extraction finishes the job without a call. The previous run's `running` extraction is already `failed` / `lease_expired` by then (`claim_job` does it on the reclaim, ADR 0014). It never re-sends calls already stored for an extraction that reached a final state.
- **One job at a time** per worker process, and **one replica**. A test over `.railway/railway.ts` asserts the worker's replicas are 1 (PR 11). So at most one parse child exists at a time. Together with the API's per-org daily cap (ADR 0014) this closes **M1-PARSE-LOAD**. More replicas or concurrency need the memory rule (container memory ÷ 2 GiB children) first.
- **Known M1 limitation, pilot gate P5 (OD24, `sec` M7):** the claim is FIFO across all orgs. One org with many due jobs delays every other org's documents. **Before the pilot:** a fair claim per org (for example the org with the oldest least-recently-served job first), or a cap on `queued + running` jobs per org, with a test that a second org's job is claimed before a flooding org's backlog drains.
- **No advisory locks.** The queue doesn't need them, so **D11 stays open** for the next advisory lock.
- **Kill switch:** `EXTRACTION_ENABLED` defaults to **false** (OD14). While it is false the worker makes **no** database query and no call: it logs `worker.disabled` once and idles. A deploy whose variables or migrations aren't in place yet therefore does nothing.

### Storage (PR 10 bucket and policies, PR 13 upload, PR 14 read)
- **Bucket** `documents`, created in a migration:
  - private;
  - `file_size_limit` **20971520** bytes (SPEC §10);
  - `allowed_mime_types` = the six types the API derives from the detected kind (ADR 0012): `application/pdf`, `image/png`, `image/jpeg`, `message/rfc822`, `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` (XLSX and XLSM), `text/csv`.

  PR 10 adds these as constants next to `MAX_FILE_BYTES` in `app/extraction/inputs/limits.py`. A pytest checks that the bucket row in the migration and `register_document`'s constants equal them (`qa` 7).
- **Paths:** `<org_id>/<document_id>/original` (the upload) and `<org_id>/<document_id>/parse.v1.json` (the parse the model read, written by the worker; ADR 0014, OD13). Both ids are lower-case UUIDs. `document_id` comes from `register_document` (ADR 0014).
- **Upload order (OD20):**
  1. `private.register_document` creates the document as `awaiting_upload`, with no job.
  2. The API uploads the object with the caller's JWT.
  3. `private.confirm_upload` checks it and enqueues the job (`awaiting_upload → received`).

  Both functions and their checks are in ADR 0014.
- **Policies on `storage.objects` for `authenticated`:**
  - **INSERT only** (`WITH CHECK`, there is no `USING` for INSERT), and only when **all** of these hold:
    - `bucket_id = 'documents'`;
    - `name` matches `^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/original$`, checked **before** any `::uuid` cast of a segment;
    - a `public.documents` row exists with that `org_id` and `id`, status `awaiting_upload`, **`uploaded_by = (select auth.uid())`** (`sec` N1: another member can't upload into someone else's pending document), in an org of the caller (`private.user_org_ids()`; every org role is `reviewer` or higher);
    - **the policy itself enforces the size and the type (owner, OD20)**, null-tolerant, in exactly this form (`sec` N3):
      - `(metadata->>'size' is null or (metadata->>'size' ~ '^[0-9]{1,12}$' and (metadata->>'size')::bigint <= 20971520))`
      - `(metadata->>'mimetype' is null or metadata->>'mimetype' in (<the six types>))`

      The bucket's own limits apply on top.
  - **Caveat, to verify in PR 10:** it is **not verified** whether `storage.objects.metadata` (size, mimetype) is already filled when the INSERT policy is evaluated.
    - If it isn't, the null-tolerant clauses pass, and **the bucket limits plus `confirm_upload` are the real enforcement**. `confirm_upload` re-checks size and mimetype from `storage.objects.metadata` against the row's declared `size_bytes` and `mime` (ADR 0014).
    - `mimetype` is the Content-Type the uploader sent, so it is a consistency check, not a type check. **The worker's SHA-256 comparison and the parse child's magic-byte detection are the real checks** of what the file is.
    - pgTAP and integration tests cover both: the policy refusing an oversize or wrong-type object if the metadata is visible, and `confirm_upload` refusing it in any case.
    - pgTAP and an integration test show that a second member of the same org can't upload to the first member's pending path.
  - **No SELECT, UPDATE or DELETE** for `authenticated` in M1 (OD8, OD21). No upsert, no overwrite, no listing. PR 10 verifies that an upload without upsert needs INSERT only. M3 decides how reviewers view originals (signed URLs, Follow-up M3-SIGNED-URLS).
- **The API (PR 13, OD9)** uploads with the **caller's JWT** plus the project's **publishable key** (the Storage API requires an `apikey` header), with `x-upsert: false`. New api variable `SUPABASE_PUBLISHABLE_KEY` (public, declared with `preserve()` like web's, so it is never confused with the secret key). The API never holds the secret key or the LLM key.
- **Worker read and write (OD6, dev only):** the worker uses the Storage API with `SUPABASE_SECRET_KEY`, which bypasses storage RLS.
  - It builds the object path itself from the job's `org_id` and `document_id`, and **asserts it equals `documents.storage_path`** before any request (`sec` L6). A mismatch is `internal_error`.
  - It reads only that object. It computes the SHA-256 of the bytes and compares it with `documents.sha256` before parsing (`source_mismatch`, OD8).
  - It writes only that document's `parse.v1.json` (ADR 0014).
  - Storage API response bodies are never logged (ADR 0014).
  - **Allowed only on Railway `dev` with synthetic data.** Under `APP_ENV=prod`, startup scans **every `os.environ` value**, not only `Settings` fields (`Settings` has `extra="ignore"`; `qa` 14, `sec` M6, N9). It refuses:
    - the presence of a `SUPABASE_SECRET_KEY` variable;
    - any value starting with `sb_secret_`;
    - any value that decodes as a JWT whose payload `role` is `service_role` or `supabase_admin` (legacy keys). The payload is decoded only, with no signature check, and values that don't parse as a JWT are ignored.

    The error names the variable, never the value. A test checks that the value appears neither in the exception nor in any log line (tested in PR 11). So a production worker can't start with such a key. Replacing the key is **pilot gate P4** (below).

### PR 10 verification (2026-12-08)
Checked against local Supabase (CLI 2.117.0, storage-api v1.72.1) by reading storage-api's source and by a live probe (`docs/plans/m1-pr10.md` → F1–F8, T1–T14). Owner decisions Q-PR10-1…19 of the same day.
- **What the INSERT policy sees.** storage-api checks the policy in a transaction that is always rolled back (`testPermission`), with `metadata = {mimetype, contentLength}` only: the client's Content-Type and the declared length. `size` is not there. The real row (with `size`) is written afterwards as superuser, without RLS. So the `metadata->>'size'` clause above always passes at check time. **As built (Q-PR10-1):** the policy checks `size` **and** `contentLength`, both null-tolerant with the same regex and bound, plus the unchanged `mimetype` clause. `contentLength` is client-declared, so **the real enforcement is the bucket row's limits plus `confirm_upload`'s check of the final `size` and `mimetype`** (ADR 0014).
- **INSERT only is enough.** Without upsert, storage-api runs a plain `INSERT` (no `RETURNING`, no `ON CONFLICT`). With `x-upsert: true` it runs `INSERT … ON CONFLICT DO UPDATE … RETURNING *`, which needs SELECT and UPDATE: refused here (T6/T7). A second upload to an existing path answers `KeyAlreadyExists` (T5). Storage answers HTTP 400 with the real status in the body's `statusCode` (403, 409, 415).
- **Owner (Q-PR10-3).** The checked row carries `owner_id` = the JWT `sub` as text (T4), so the policy also requires `owner_id = (select auth.uid())::text`, matching `confirm_upload`'s owner rule.
- **The bucket row carries the limits** (owner, 2026-12-08): `file_size_limit = 20971520` and `allowed_mime_types` = the six types. They are what still applies to a signed upload, which skips RLS (`uploadFromRequest` reads them as superuser). Pinned by pytest P2 (live row = `limits.py`), P5 (413 / 415 on signed uploads) and a mutation check.
- A `postgres`-owned `SECURITY DEFINER` with `search_path = ''` reads `storage.objects` when called as `authenticated` (T10); hosted is checked in 16b.
- A direct `DELETE` on `storage.objects` raises `42501` unless `storage.allow_delete_query = 'true'` (trigger `protect_objects_delete`): M1-ORPHANS must delete through the Storage API or set the flag.

**Q-PR10-4, `sec` ruling (2026-12-08): signed upload URLs and signed TUS are an accepted residual risk.** Any member can sign an upload for their own `awaiting_upload` path directly against storage-api; signing passes the INSERT policy, and the later upload runs as superuser without RLS, so the policy's metadata clauses don't apply. Accepted because the trust equals a direct upload by the same member to the same path, and these controls still hold:
1. the bucket row's limits (above);
2. no overwrite: signing checks `x-upsert` against the INSERT-only policy, so every token is `upsert: false`, and a second upload to an existing path is a conflict;
3. the token's owner is recorded as `owner_id`, and `confirm_upload` requires it to equal `uploaded_by`;
4. `confirm_upload` re-checks the final `size` and `mimetype`;
5. **the worker treats the stored object as untrusted and checks its SHA-256 against `documents.sha256` before any parse. Mandatory (PR 14)**, because a member can also put other bytes at their own pending path before the API's upload, which then sees 409 and resumes (`sec` M2; PR 13/14 test).

Known consequence (`sec` M1): a token signed before a takeover could create the object after it, with the old uploader as owner, and the row would be stuck. **Narrowed, not closed, by two rules together** (owner, 2026-12-08/09; `sec` delta M-A): (1) the takeover age is 3 hours on `updated_at` (ADR 0014); (2) the INSERT policy accepts the uploader only while `updated_at` is under 45 minutes old, and `register_document` refreshes `updated_at` when the uploader resumes. So any token was signed at most 45 minutes after the row's last refresh and expires 2 hours later (hosted Supabase's signed-upload lifetime), before a takeover is possible. **Residual (`sec` PR 10 review L-2):** the token's expiry is checked when the upload starts, so a slow transfer that started before the expiry and completes after the 3-hour takeover can still create the object with the old uploader as owner; the row then stays stuck (`P0409`) until M1-ORPHANS. The lifetime itself is verified on the hosted project in PR 16b (L-1). Revisit if `UPLOAD_SIGNED_URL_EXPIRATION_TIME`, the TUS URL expiry or storage-api's signing change.

### Secrets and variables per service
| Service | Secret (owner sets, `preserve()`) | Never |
|---|---|---|
| `api` | `DATABASE_URL` (`po_api`), `DATABASE_CA_CERT`, `SUPABASE_PUBLISHABLE_KEY` (public, preserved for clarity) | `SUPABASE_SECRET_KEY`, `LLM_API_KEY` |
| `worker` | `DATABASE_URL` (**`po_worker`**, replaces today's reference to the api's), `SUPABASE_SECRET_KEY` (**dev only, P4**), `LLM_API_KEY` (a dedicated key, workspace spend cap) | `po_api` credentials |
| `web` | `NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY` | any server secret |

Plain variables:
- **Worker:** `LLM_PROVIDER`, `LLM_EXTRACTION_MODEL`, `LLM_MAPPING_MODEL`, `LLM_EFFORT`, `STORAGE_BUCKET`, `EXTRACTION_ENABLED`, `EXTRACTION_DAILY_COST_LIMIT_USD`, `WORKER_LEASE_SECONDS` (optional). `DATABASE_CA_CERT` stays a reference to the api's.
- **API:** `STORAGE_BUCKET`, `EXTRACTION_DAILY_LIMIT_PER_ORG`.

Declared in `.railway/railway.ts` by PR 11 / 16a; values set by the owner after the final merge. That the model ids equal the committed `baseline.json`'s is a **16b checklist step** (checked by hand before `EXTRACTION_ENABLED=true`), not something IaC can assert.

**As built (PR 16a, noted 2026-12-20 after the whole-diff review):** `STORAGE_BUCKET` and `WORKER_LEASE_SECONDS` are **not** Railway variables: the bucket is a constant and the lease keeps its default (`railway.test.ts` fails if either is declared; F1 of `docs/plans/m1-pr16a.md`). The worker also gets `LLM_MAX_OUTPUT_TOKENS`. The api's two values (`SUPABASE_PUBLISHABLE_KEY`, `EXTRACTION_DAILY_LIMIT_PER_ORG`) are set by the owner **before** the final merge (`docs/runbooks/railway.md` §8.1 steps 6–8), since the merged api refuses to start without them; the worker's secrets after it (§8.2).

### Process hardening
- The worker must be **`exec`ed**, with no shell or launcher holding the secrets (ADR 0012).
  - The API image's `CMD` already uses `sh -c "exec …"`.
  - The worker's start command in `railway.ts` is `python -m app.worker`. Whether Railway runs it through a shell is **not verified**. PR 11 either makes it explicit (`sh -c "exec python -m app.worker"`) or 16b's smoke proves PID 1 is Python.
- `isolate._make_parent_undumpable()` already runs before the first parse child. The image runs as uid 10001.
- **M1-PARSE-NET (OD16):** M1 only does the deploy smoke checks (16b): on Railway a parse child can't `fork` and can't read the worker's `/proc/<pid>/environ`, and the worker is PID 1 or `exec`ed. Restricting the child's network (seccomp, Landlock or a network namespace) moves to **before the pilot**, because M1 sends only synthetic documents.

### Pilot gate P4: no Supabase secret key on the worker
The secret key bypasses storage RLS for every org. It is also the `service_role` key, which can still write `organizations`/`memberships` through the Data API without an audit row (A20). It may stay on the dev worker only.

**Scope:** pilot users go **only on the production project**. `po-agent-dev` stays invite-only (`enable_signup = false`, as today) until P4 closes, so no real user's documents ever sit where the key lives.

Options examined:

| Option | How | For | Against |
|---|---|---|---|
| A. Storage policy `to po_worker` | `storage.objects` INSERT/SELECT `to po_worker`, scoped by `bucket_id` and the `po.worker_org_id` prefix | Same RLS model as the tables; no storage secret | **Not reachable as is.** The Storage API authenticates a JWT and switches to the JWT's `role`. A database login like `po_worker` sees only `storage.objects` *metadata* through SQL, never the bytes. Reaching such a policy through the Storage API needs a JWT with `role: po_worker`, signed with the project's signing secret (legacy HS256 JWT secret), which is a stronger secret than the one it replaces (it can mint any user's token). Rejected unless Supabase offers a scoped way to issue such tokens (recheck at P4) |
| B. Supabase Storage S3 access keys | An S3 key pair (Storage → S3 access keys) on the worker, used with SigV4 | Storage only: can't reach the Data API, Auth or the DB; can be revoked alone | Still a long-lived secret on the worker, with full read/write on every bucket and org (no RLS). Needs a SigV4 client: `boto3` is large (R8), a small signer over `httpx` is code to maintain. Availability and limits on the hosted plan not checked yet (enabled locally in `config.toml` `[storage.s3_protocol]`) |
| C. Bytes in Postgres | `confirm_upload` (ADR 0014) also stores the original (≤ 20971520 bytes) in a `private` table; `po_worker` reads it under its org-scoped policy; `parse.v1.json` becomes a column | **No storage credential at all on the worker**; tenant scoping by the same per-transaction org setting | Database size and backups (Free 500 MB; Pro 8 GB included); 20 MB rows through the pooler; reads must fit the 8 s `statement_timeout` (measure); the bytes are kept twice while Storage keeps the original for M3 |
| D. Signed URL in the job | The API, as the user, creates a signed download URL and stores it on the job | No secret on the worker | A bearer credential stored in the DB; its TTL must outlive queue delays and retries. Rejected |
| E. Worker asks the API | An internal API endpoint returns the bytes | No storage secret on the worker | Needs a service-to-service credential: the same problem moved. Rejected |

**What closes P4:**
1. The owner picks B or C (or A, if Supabase offers scoped tokens by then), after a measured spike: C's read time for a 20 MB file within the timeouts, and B's availability on the plan.
2. It is built.
3. These tests pass:
   - startup under `APP_ENV=prod` refuses the `SUPABASE_SECRET_KEY` variable, and any environment value that is `sb_secret_…` or a `service_role`/`supabase_admin` JWT (exists from PR 11);
   - a test over `.railway/railway.ts` evaluated for `production` asserts the worker declares no `SUPABASE_SECRET_KEY`;
   - a deployed check lists the production worker's **variable names only** and finds no `SUPABASE_SECRET_KEY`;
   - for B: a test that the S3 credentials are refused by the Data API;
   - for C: pgTAP showing `po_worker` reads another org's bytes as zero rows.
4. **The legacy JWT API keys (`anon` / `service_role` JWTs) are disabled on the production project** (`sec` M6). The owner does this in the dashboard; it is checked with a request that a legacy key gets 401.
5. A20's row is updated with the result.

### Supersedes
- **ADR 0004**, last decision bullet ("the worker uses `service_role`, which bypasses RLS"): the worker uses `po_worker` (no BYPASSRLS, org-scoped policies). The secret key is used only for Storage, only on dev, until P4.
- **ADR 0008**, "One image, two services" ("until M1 it connects as `po_api`…"): the worker connects as `po_worker` with its own `DATABASE_URL`. `DATABASE_CA_CERT` stays a reference to the api's.

### PR 11 as built (2026-12-09)
Plan `docs/plans/m1-pr11.md`, approved with Q-PR11-1…14; probe W1–W5. Where this section differs from the text above, this section wins.
- **Two migrations** (Q-PR11-1): `20261209102052_worker_role.sql` (role, grants, policies, the jobs check) and `20261209102054_claim_job.sql` (alone, for review). pgTAP `15_worker_role` and `16_claim_job`; 00, 07, 08, 12, 13, 14 extended. PR 10's temporary worker helper is gone: 07, 08 and 12 act as the real `po_worker` with its real grants, policies and org setting.
- **Role:** as above, no password in the migration (`roles.sql` locally: `po_worker_local_only`). `postgres` gets ADMIN on the role it creates (PG 16+, CREATEROLE; W1), so pgTAP grants itself SET on `po_worker` inside a rolled-back transaction; no permanent membership. USAGE on `public` is granted explicitly (locally it came only through PUBLIC; W3) and on `private`.
- **Grants:** exactly the table above, with the column lists of the plan (D1); `extractions` UPDATE = ADR 0014's 18 result columns; `llm_calls` INSERT = every column except `id` and `created_at`. Explicit (no-op) revokes on every other M1 function and trigger function state the "nothing" row.
- **Policy form (deviation):** `org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid`, in `USING` and `WITH CHECK` as the command has them. The `(select …)` wrapper reads the setting once per statement: Supabase's advisor `auth_rls_initplan` rejects the unwrapped form. Same semantics: unset or empty matches nothing.
- **`claim_job`:** as "Job queue" above. Errors (Q-PR11-3): a bad or null `p_worker`, or a null lease → `P0400` `invalid input`; not READ COMMITTED → `P0425`. `#variable_conflict use_column`, alias-qualified columns, qualified types.
- **New invariant (Q-PR11-4):** `jobs_queued_has_attempt_left` = `check (status <> 'queued' or attempts < max_attempts)`. A job requeued at its last attempt would otherwise be neither claimed nor swept, and its document would stay `received` forever.
- **Org-setting helper:** `app/worker/db.py` `scoped_to_org(conn, org_id)` (Q-PR11-5); a test checks it is the only place in `app/` that names `po.worker_org_id`, and an integration test as `po_worker` that it is transaction-local.
- **Secret scan (P4; Q-PR11-6, `app/secret_guard.py`):** runs first in **both the worker and the API** under `APP_ENV=prod`. It matches `sb_secret_` and admin-role JWTs **anywhere in a value** (a key inside a URL or `Bearer …` counts), plus, by name and even when empty, the `SUPABASE_SECRET_KEY` variable and any variable named `JWT_SECRET` or `…_JWT_SECRET` (the legacy signing secret can mint a `service_role` token; `sec` L-4). `prod` in any spelling of the name `APP_ENV` (`app_env`, …) turns the scan on (`sec` L-3). It raises `StartupRefusedError` and logs `startup.refused` with the variable names only; the worker exits 2. Image smoke checks (`smoke-images.sh`) confirm the refusal and that the dummy value is absent from the logs.
- **Exec check (Q-PR11-7, `app/worker/process.py`):** the start command stays `python -m app.worker`. Deployed and on Linux only, the worker reads its parent from `/proc`: a shell parent (`sh`, `dash`, `bash`, `ash`) or a parent it can't name → `worker.not_exec` with `reason` `shell_parent` or `parent_unreadable`, exit 3 (fail closed, owner 2026-12-09; `sec`). An unreadable parent is read once more, PPID included, and the new parent gets the same rule; PPID 1 is no exception, because PID 1 can itself be a shell. PPID 0 (the container runtime) passes. It always logs `worker.process` (pid, parent name). 16b reads the deploy logs for a restart loop (m1.md PR 16b).
- **IaC (Q-PR11-8…10):** `.railway/railway.ts` declares the worker's `DATABASE_URL`, `SUPABASE_SECRET_KEY` (`dev` only, per-environment flag) and `LLM_API_KEY` as `preserve()`, `LLM_PROVIDER = anthropic`, the model ids, `EXTRACTION_ENABLED = "false"`, and the api's `SUPABASE_PUBLISHABLE_KEY` as `preserve()`. `.railway/railway.test.ts` (`node --test`, CI `images` job) pins them, the worker's single replica, that only the `dev` worker has the secret key, and that no environment but `dev` evaluates. The guard that throws when the key is asked for with `APP_ENV=prod` has no test until a `production` environment exists (add it with P1). **The model ids equal `baseline.json`'s is now a test**, not only a 16b check (16b keeps the manual look). The variables of "Plain variables" without a `Settings` field yet (`STORAGE_BUCKET`, the caps, `WORKER_LEASE_SECONDS`, `LLM_EFFORT`) come in 16a.
- **Tools:** `set_api_role_password` and `check_api_role` take `--role {po_api,po_worker}` (allow-list; default `po_api`). The `po_worker` profile (Q-PR11-12) never calls `claim_job`. It also checks the role's whole surface on the target itself (schemas, functions, tables and views), because pgTAP proves it only locally and hosted PUBLIC defaults may differ (`sec` L-2). Runbook: `supabase-project.md` §4b.
- **Open, for 16b:** hosted role creation and pooler login as `po_worker.<ref>` (R2); what `railway config plan` shows for new `preserve()` variables (R4; `railway.ts` exports only its default program, as before); the worker's `DATABASE_URL` still references the api's until the owner replaces it right after `config apply` (Q-PR11-11; PR 12 adds a startup refusal when extraction is enabled and the user isn't `po_worker`).

### PR 12 as built (2026-12-13)
Plan `docs/plans/m1-pr12.md`, approved with Q-PR12-1…12 and option (a) for the requeue bound; probe P1–P5 passed. Where this section differs from the text above, this section wins.
- **Requeue cap (owner, option (a); closes M1-ATTEMPTS, PR 11 `sec` L-1).** Migration `20261213092651_jobs_attempts_guard.sql`: `jobs.requeues` (0–20, `po_worker` SELECT/UPDATE, 0 on insert) and the trigger `jobs_attempts_guard` (`before update`, no column list). When `attempts` or `requeues` changes, `postgres` passes (so `claim_job`'s + 1 does), `po_worker` passes only `attempts − 1` **with** `requeues + 1` **and** `running → queued`, and any other role gets `42501` "attempts change not allowed for this role". The guard uses `current_user`, like PR 10's guards: inside the definer it is `postgres`, in the worker's own statements `po_worker` (a `session_user` guard would refuse every real claim). A configuration or deferred outcome at `requeues = 20` ends **final** with `requeue_limit_reached`; a 21st requeue is `23514` (backstop). Transient requeues don't count; `max_attempts` bounds them.
- **Settings:** `EXTRACTION_ENABLED` (bool, default false) and `WORKER_LEASE_SECONDS` (default 1500): refused outside 1500–7200, so the Python lease always equals `claim_job`'s clamped one (Q-PR12-2), and below `PARSE_TIMEOUT_SECONDS + 15 + 2 × (LLM_TIMEOUT_SECONDS + 60) + 60`. Errors name the setting, never the value.
- **Queue (`app/worker/queue.py`):** `claim()` in its own READ COMMITTED transaction. `fenced()` begins, scopes the org, then `select … for update` on id, org, `locked_by`, `lock_token` and `status = 'running'`. Every job UPDATE repeats that predicate and must change exactly one row, else `FencedError` (rollback, `worker.fenced` with the job id only). The `extra` hook (PR 14's extraction row) runs after the fence and before the job update, never when fenced out. Times use the DB clock: transient `now() + 30 s × 4^(attempts−1) × U(0.8, 1.2)` (Python computes only the seeded delay), configuration `now() + 15 min`, deferred the next UTC midnight. A transient at the last attempt is final with that code.
- **Codes (`app/worker/errors.py`):** one class per code, exhaustive over `LLMErrorCode`, the parse codes and the call failure codes; `llm_replay_miss` final; an unknown code ends `internal_error`. A step raises `JobError(code)`; any other exception ends `internal_error`, a `DBAPIError` `db_unavailable`. Logs carry the class name only (`worker.tick_failed`, `worker.step_failed`, `worker.finish_failed`).
- **PR 12 / PR 14 boundary (Q-PR12-3):** PR 12 writes the job row and the document's queue transitions (`start`: `received → extracting`, clearing `spend_limit_reached`; final: `failed` with the code; deferred: `extracting` + `spend_limit_reached`). `extracting → extracted` and the extraction rows are PR 14's, through `extra`.
- **Entry point:** `EXTRACTION_ENABLED=false` → `worker.disabled`, then idle until SIGTERM: no engine is ever created (tested with every engine/connect path patched to fail). True → the `DATABASE_URL` user must be `po_worker` or `po_worker.<ref>` before connecting, then `session_user` and `current_user` must both be `po_worker` (exit 4, `worker.wrong_db_user`, no name logged); with no registered step the worker exits 5 (`worker.no_step`) until PR 14 registers `extract_document`. One job at a time per process; a tick that ran a job looks for the next one at once.
- **From `sec` (T10, 2026-12-13):** `lease_expired` and `upload_mismatch` are not worker codes (the status guards refuse them from `po_worker`; a run ending with one would stay `running` and be re-run, paying again): a step returning one ends `internal_error` (M-1). The `extra` hook fails closed: any exception rolls the transaction back and the run ends `internal_error` in a fresh fenced transaction; a hook that commits or rolls back is treated as fenced out (M-2). A failed login during the identity check logs `worker.db_unreachable` with the class name only and exits 6 (L-1). A `DBAPIError` from a step is `db_unavailable` (transient) only without a SQLSTATE or for 08xxx, 53xxx, 57P0x, 57014, 55P03, 40001, 40P01; any other (a guard's 42501, 23xxx, P0xxx) is a bug and ends `internal_error` (L-3). Q-PR12-9 ruling: no `run_after` floor on a −1 requeue (with the cap it adds no safety, and a deferred run in the last minute before UTC midnight would be refused).
- **Not done here:** graceful release on SIGTERM (Follow-up M1-GRACEFUL-RELEASE, after 16b); `WORKER_LEASE_SECONDS` in `.railway/railway.ts` (16a).

### PR 13 as built (2026-12-15)
Plan `docs/plans/m1-pr13.md`, approved with Q-PR13-1…14 and the owner's R2 condition; probe P1–P6. Where this section differs from the text above, this section wins.
- **Read-back policy (owner 2026-12-14, option 1).** Migration `20261213232829_upload_readback.sql` adds `documents_select_own_pending` on `storage.objects`: the object's owner, the path regex (casts only inside `CASE`), an own `awaiting_upload` row in one of the caller's orgs, **and** `current_setting('storage.operation', true) = 'storage.object.get_authenticated'`. storage-api sets that per request from the route, never from the client. So the uploader can `GET /object/authenticated` their own pending object and nothing else: sign / sign_many (a signed download reads as superuser and would outlive confirm, P1), list, list_v2, info, HEAD, copy and upsert are refused, and a signed upload with `x-upsert: true` is refused too. After `received` / `failed`, or a takeover with a late object, nobody reads it (OD21 otherwise unchanged).
- **Fail closed on drift.** A storage-api that renames or stops setting the operation makes the policy false: the read-back answers 409 `upload_incomplete` and pgTAP 18 plus the integration tests go red. The hosted project's version is checked in 16b (Follow-up M1-STORAGE-DRIFT).
- **Storage client (`app/storage.py`).** The caller's JWT and `SUPABASE_PUBLISHABLE_KEY`, `x-upsert: false`, `trust_env=False`, no redirects, 60 s / 5 s connect. The real status comes from a 400 body's `statusCode` (a string in v1.72.1); "already exists" is `error: "Duplicate"`; an expired JWT is 403. The body is read at most 4 KiB, parsed and dropped: never logged or raised. Upload: 429 / 5xx → 503 `storage_unavailable` (Retry-After 5), 413 → 413, anything else → 500. Read-back: 403 / 404 → 409 `upload_incomplete`; it hashes at most `MAX_FILE_BYTES + 1` bytes.
- **Storage unconfigured** (only possible locally) is 500 `internal_error`, not D4's 503 (owner 2026-12-15).

### PR 14 as built (2026-12-15)
Plan `docs/plans/m1-pr14.md`, approved with Q-PR14-1…14, the owner's condition on `parses` and D2a; probes P1–P4 (P5 is the integration cleanup). Where this section differs from the text above, this section wins.
- **The `extra` hook gets a `HookSession`, not the connection (closes M1-EXTRA-COMMIT; `app/worker/hook.py`).**
  - Probe P2 confirmed the hazard: a SQL `COMMIT` / `END` inside a savepoint commits the outer transaction, and `AsyncConnection.in_transaction()` still returns True afterwards, so PR 12's after-the-fact check could miss it.
  - The session has one method, `execute`, and accepts only a `HookStatement`. The only way to build one is `hook_statement()`, at import time. After `sec` PR 14 M-1 it is an **allowlist**: the SQL must be `update public.documents` / `update public.extractions` or a `select`; it may not contain `;`, `--`, `/*`, `"`, `$` or `\`; words that insert, delete, lock, return rows, use a CTE or reach the session (`insert`, `delete`, `with`, `returning`, `into`, `for update|share`, `notify`, `set role`, …) are refused; the only `pg_*` names allowed are `pg_catalog.now` and `pg_catalog.bool_or`, and the only functions are `now`, `bool_or`, `sum`, `count`, `max`, `min`, `coalesce` and `cast`. So no transaction control, no second statement and no session change (`pg_settings`, `U&"set\005fconfig"`, `lo_*`, `pg_sleep`) can reach the DB. The session is dead once the hook returns.
  - `_run_extra` runs the hook inside a savepoint (`begin_nested`). It reads the session state before and after: the xid, `po.worker_org_id` and `current_user = session_user` (`worker/db.py` `SESSION_STATE`). The backstop: a changed state, a closed transaction or an inactive savepoint is `FencedError`, and the rollback drops any scope change (tested on the real DB with a session-level and a transaction-local `set_config` reached past the session; no pooled connection keeps the other org).
  - A hook that raises is rolled back to its savepoint, and **the run ends `internal_error` in the same fenced transaction**. This intentionally replaces PR 12's fresh-transaction path. Any non-success end also fails the run's `running` extraction there (D5, Q-PR14-5).
  - Tested on the real DB (`tests/worker/test_extra_hook_integration.py`): 16 commit / rollback / error variants × (succeed, finish), with a control, a kept session, a real `23514`, the hazard pinned, and a backstop bypass. Every `HookStatement` in `app/` is re-validated by a test, and the schema-qualified SQL test treats `hook_statement` like `text`.
- **Bucket `parses` (Q-PR14-2 (b), owner's condition).**
  - Migration `20261215132030_parses_bucket.sql` adds one row: private, `file_size_limit` 20971520, `allowed_mime_types` `['application/json']`, and **no policy on `storage.objects`**. So no member, publishable key, `po_api` or `authenticated` role can read, sign, list, write, update or delete in it.
  - pgTAP 19 (33 checks, including a positive control on `documents`).
  - Integration: an org admin's own JWT gets nothing from download, sign, list or the public URL, with a valid-JWT control.
  - Retention: Follow-up M1-PARSES-RETENTION, before the pilot.
- **The API never holds the secret key (D2a).**
  - `enforce_no_admin_secrets` takes `refuse_in`. The worker refuses the key under `prod` (as before). The API refuses it under `dev` and `prod`, i.e. everywhere but local, where the shared `.env` may hold it for the worker.
  - An AST test checks two things. `app/api`, `app/services` and `app/storage.py` never import `app.worker`, never read `supabase_secret_key` and never name `parses`. Only `config.py`, `worker/storage.py` and `worker/__main__.py` (which passes the key to `WorkerStorage.create` once) read the attribute.
- **Worker storage client (`app/worker/storage.py`, D2).**
  - Headers: `apikey` + `Authorization: Bearer` with the secret key. `trust_env=False`, no redirects, 60 s / 5 s connect, never `repr`ed.
  - Paths are built from ids only. The original's path must equal `documents.storage_path`, else `internal_error`.
  - The download is streamed and capped at `MAX_FILE_BYTES + 1`. An oversize body or another SHA-256 is `source_mismatch`, checked before anything is parsed.
  - Real status from a 400's `statusCode`:
    - 429 / 5xx → `storage_unavailable` (transient);
    - **401 / 403 → `storage_auth`**, a new **configuration** code (Q-PR14-13: a key problem never fails a user's document);
    - other 4xx → `source_missing` on the download, `internal_error` on the parse record;
    - a 404 on the parse record read means "no record".
  - Bodies are read at most 4 KiB and never logged (`worker.storage_error` carries op and status only). The helpers are shared with `app/storage.py` through `app/storage_errors.py`.
- **Entry point.**
  - With `EXTRACTION_ENABLED=true`, a missing or invalid `EXTRACTION_DAILY_COST_LIMIT_USD`, `SUPABASE_URL`, `SUPABASE_SECRET_KEY`, LLM key or model id, or an unpriced model, exits **7** (`worker.config_missing`, names only) before any connection (Q-PR14-6).
  - The storage and LLM clients are built once and shared by every job. `STEPS` maps `extract_document` to a factory that takes them.
  - The parse runs through `asyncio.to_thread`. The loop keeps running and a stop is honoured when the tick ends (P4, tested).
  - Still one job at a time, so at most one parse child per process (M1-PARSE-LOAD).

### PR 16a as built (2026-12-16)
Plan `docs/plans/m1-pr16a.md`, approved with Q-PR16a-1…16 and the owner's addition to Q-PR16a-11; probes P1–P4 (T1). Where this section differs from the text above ("Plain variables"), this section wins.
- **Variables (`.railway/railway.ts`).** Worker: `LLM_EFFORT = "medium"` and `LLM_MAX_OUTPUT_TOKENS = "16000"` (equal to `evals/run.json`, so the deployed worker runs under the eval condition; a test compares them), `EXTRACTION_DAILY_COST_LIMIT_USD = "5"` (closes M1-DEPLOY-COST-LIMIT). API: `EXTRACTION_DAILY_LIMIT_PER_ORG = "200"`. `EXTRACTION_ENABLED` stays `"false"`. **Not declared:** `STORAGE_BUCKET` (a constant in `app/storage.py`, Q-PR13-7, so it was never a setting) and `WORKER_LEASE_SECONDS` (the code default). `railway.test.ts` pins every literal, the api's exact list and the forbidden names; `apps/api/tests/test_railway_values.py` runs the literals through `Settings` and `missing_worker_settings`.
- **The api's two variables are set by hand before the merge** (`railway.md` §8.1): the M1 api refuses to start without them, and the merge deploys it. The IaC declares the same values, so the post-merge apply adopts them. No `config apply` between those two moments.
- **Restart-loop check moves to right after the merge** (not after 16b's apply): the exec check runs with extraction off too. Pre-check before the merge: `railway ssh` → `cat /proc/1/comm` = `python`.
- **Operator tools (owner only, never CI or agents; `apps/api/tools`):** `deployed_smoke` (acceptance criterion 1: six synthetic types, one at a time, final within 120 s, schema-valid), `hosted_storage_check` (R9, M1-STORAGE-DRIFT, the signed-upload lifetime, the `parses` refusals; its one database call is `register_document` over `po_api` with the uploader's own claims, Q-PR16a-9), `rerun_document` (`private.admin_rerun_document` as `postgres`). Passwords and strings only through hidden prompts; outputs carry hosts, ids, statuses and counts only. The two database tools refuse any hosted project but dev (`ynscpsuhflxyklsfhdei`), even with `--confirm-host` (owner, 2026-12-16).
- **Probes (T1).** Locally: the read-back flow passes end to end; a signed upload token's `exp − iat` is 7200 s; TUS gives no `Upload-Expires` (stays a manual note). In the CI image: a forked child dropped to `app` with `RLIMIT_NPROC` 0 can't fork and can't read a non-dumpable PID 1's `environ` (and can without the call, so the 16b snippet isn't vacuous).
- **"Secrets and variables per service"** says IaC can't assert that the model ids equal `baseline.json`'s; since PR 11 it is a test (F8).
- **Unverified until 16b:** whether Railway waits for the `migrate` run, staged-variable behaviour, `preserve()` on a missing variable, `railway ssh` on this plan, the hosted storage-api version.

### 16b fix: the read-back behind Smart CDN (2026-12-29)
Found in `railway.md` §8.2 step 7 (`hosted_storage_check`): the uploader's own pending object didn't read back (404), and the API's resume answered 409 `upload_incomplete`. Fail closed: nothing was confirmed. Owner approved option א on 2026-12-29. Where this section differs from "PR 13 as built", this section wins.
- **Cause.** The hosted project runs storage-api **v1.112.1** (local and CI ran the CLI 2.117.0 default, v1.72.1). Its Supabase org is on **Pro**, and Smart CDN is "automatically enabled" on Pro and above (supabase.com/docs/guides/storage/cdn/smart-cdn). The CDN turns `GET /object/authenticated/...` into `GET /object/info/authenticated/...` at storage-api first, with route operation `object.get_authenticated_info` (no `storage.` prefix; `GET_AUTH_OBJECT_INFO` in v1.112.1's `operations.js`). The policy passed only `storage.object.get_authenticated`, so the info found no row (`NoSuchKey`). The direct GET route itself didn't change. What the CDN does after a successful info isn't documented: a GET to storage-api, or bytes from its cache. **Storage logs of the 7c re-run (2026-12-30)**: not every request goes through the info. The tool's pending reads logged two `info/authenticated` 200 and no matching GET (where the bytes came from is an open question), while the API's resume read-back, from Railway, reached storage-api as a direct `GET /object/authenticated/...` (`storage.object.get_authenticated`, 200) with no info before it. After confirm every info was refused and no GET appeared.
- **Policy** (migration `20261229140006_readback_cdn_info.sql`; the applied `20261213232829` is not edited). The same predicate: owner, path regex with casts inside `CASE`, own `awaiting_upload` row, caller's org. The operation clause now passes exactly `storage.object.get_authenticated` and `object.get_authenticated_info`. A leading `storage.` is stripped and the names are compared without it, so either spelling passes. Still refused: sign, sign_many, get_signed, list, list_v2, HEAD on `/object/authenticated` and `/object/<bucket>` (`object.head_authenticated_info`), info_public, copy, upload/upsert, s3. storage-api exposes a HEAD for every GET route, so HEAD on the info URLs carries the info operation: headers only, for the uploader only, while pending (`sec` L3, integration test). `sec` traced every route in the v1.112.1 source: the operation is set from route config only (never from a client header), and only the authenticated GET, the info routes and their HEADs carry the two names. `GET /object/info/<bucket>/*` shares the info operation with `allowInvalidJwt`; without a valid JWT the caller is anon, which this policy never admits (integration test). The file drops and creates the policy. The CLI sends a migration's statements and its history row as one implicit transaction: a probe migration that failed after the drop left the policy in place and wrote no history row (local, 2026-12-29). Hand mutations: removing the prefix strip, adding HEAD, an unescaped dot and dropping the status clause each fail pgTAP 18. Two survive and are equivalent: dropping `d.uploaded_by`, because `documents_select_member` shows a pending row to its uploader only; and a `g` flag, which changes nothing with `^`.
- **What the info exposes:** metadata of the uploader's own pending object (size, type, etag, times, version), never the bytes, and only to the uploader. Another member or another org gets no row in storage-api. The CDN caches per JWT (docs: "each user can have different security policies"; 7c re-run: a second session of the same user was refused), so a cached copy is never served across users or orgs.
- **Cache-Control: not added.** The docs say that with Smart CDN "the asset is cached on the CDN for as long as possible", and that `cacheControl` controls "how long assets are stored in the browser". Nowhere do they say `no-store`, `no-cache` or `max-age=0` keeps an object out of the CDN. That holds for the plain upload and for a signed upload URL (`uploadToSignedUrl` takes `cacheControl`, but whoever holds the URL sets it). So a header would prove nothing. It is not sent and not relied on.
- **Read-back cache nonce (added; wording corrected after the 7c re-run of 2026-12-30).** The docs call "a unique query string such as cacheNonce" a way to bypass the cache. Every read-back (`app/storage.py`) sends a fresh 128-bit `cacheNonce`, and `hosted_storage_check` does the same, its pending info included. Without a CDN the parameter is ignored (local integration tests). **What the hosted run showed** (`progress.md`, 16b step 7c re-run): the nonce read of the pending object was a `MISS`; the plain read right after it was a `HIT`, with nothing else having fetched the plain URL. So the nonce is evidently not part of the bytes' cache key (the key isn't documented), and a nonce read **does** leave a copy that a later plain read with the same JWT can hit. What the nonce does do: storage-api authorizes the request again, through the info or the direct GET (the tool's pending nonce GET logged only an info; the API's read-back only a GET). After confirm the nonce read and info were refused (404) while the plain read was a `HIT`. Whether an authorized nonce read could take its bytes from the cache isn't known (the pending one was a `MISS` because nothing was cached yet), and the design doesn't depend on it (next bullet). The applied migration's comment ("never leaves a reusable cache entry") is wrong on that point; this section wins.
- **No stale copy can be confirmed.** (1) storage-api authorizes every read-back with a nonce again, through the info or the direct GET, so the read-back works only while the caller may still read the pending object; whether its bytes come from storage or from the CDN, they are of that one object (2). (2) A `documents` object is insert-only for members: no UPDATE or DELETE policy, upsert refused, a signed upload with upsert refused. Each document has its own path, so a path never holds two different objects. (3) `confirm_upload` takes size and type from `storage.objects` and compares the caller's hash with the registered one: different bytes end `upload_mismatch`. (4) Unchanged: the worker re-hashes the bytes it downloads before parse (`app/worker/storage.py` `download_original`), so any other bytes end `source_mismatch` and are never parsed (unit test `tests/worker/test_storage.py`, integration `test_a_swapped_object_is_source_mismatch_and_never_parsed`). The worker sends no nonce. It reads with the secret key, so a cached copy could only be of the same insert-only object, and a wrong one fails its hash.
- **Residual risk (presented with option א, which the owner approved on 2026-12-29; `sec` review of 2026-12-29: acceptable, uploader-only and their own bytes).** Once confirmed, storage-api refuses everyone. While the object is pending, the uploader can still send a plain GET with their own JWT, outside the API. The CDN may cache that response and keep serving it **to that uploader only** until the JWT expires (1 h by default, `jwt_expiry`; the expiry bound is from the docs, not tested). The docs add that an invalidation or purge "can take up to 60 seconds", and nothing purges on confirm. A `HIT` isn't checked with storage-api (7c re-run: a `HIT` after confirm), so removing the uploader from the org or deleting the document doesn't end the window either. What leaks: only bytes the uploader uploaded. OD21 is weakened only toward that uploader, and only for that window. Since the 7c re-run (2026-12-30) it can't be excluded that the API's own read-back seeds that copy: it uses the uploader's JWT, and the tool's nonce read (outside Railway) left a copy that a plain read with the same JWT hit. The API's read-back itself showed in the Storage logs as a direct `get_authenticated` with no info first; whether that path stores a copy is unknown. Either way the uploader still has to send a plain GET outside the API to use it. Same bound: that uploader, their own bytes, that JWT (the run's second session was refused, so the copy is per JWT, not per user). `sec` re-check (2026-12-30): acceptable as accepted on 2026-12-29; no path gives cached bytes to another member, another org, the outsider or anon. `hosted_storage_check` reproduces the scenario on purpose: one plain read while pending. After confirm:
  - A plain read or plain info that succeeds prints `CACHED` only with the CDN's proof (`cf-cache-status` HIT or STALE) and only if the run's controls held; otherwise it is a FAIL. REVALIDATED and UPDATING are not proof: storage-api itself approved the request (`sec` M1).
  - The same read and info with a fresh nonce must be refused, whatever the CDN says. A 200 there (HIT or not) would mean a nonce no longer makes storage-api authorize the read again, and claim (1) above would be false. On 2026-12-30 both were refused (404).
  - A plain read with a second session of the uploader, never used before, is reported separately. `CACHED` there means the CDN caches per user, not per JWT, so the window isn't bounded by the JWT's expiry (`sec` L4). Record it if it shows up. A purge on confirm (the worker holds the secret key) would then be the owner's call.
  - The outsider must always be refused.
- **Depends on the plan.** Smart CDN is on because the org is on Pro. A plan change, or Smart CDN turned on or off, changes this path: re-run `hosted_storage_check` (§8.2 step 7c) after it. The policy holds either way: without the CDN only the direct GET is used (local), with it the info comes first.
- **Version pin.** storage-api pin: `v1.112.1` (`supabase/storage-api-version`). CI copies it to `supabase/.temp/storage-version` before `supabase start` in the `db` and `e2e-auth` jobs, then checks that the running image has exactly that tag (an explicit CI change; `tests/test_ci_workflow.py` pins both steps' exact text). The storage integration tests stop with a clear message on an older local storage-api (`tests/integration/storage_support.py`). Locally the same copy, then `supabase db reset`: a database restored from a v1.72.1 backup kept an index without `COLLATE "C"`, so every upload on v1.112.1 failed with `42P10` until the reset (`supabase-project.md`, Notes). pgTAP 18's simulated upsert now uses v1.112.1's conflict target `(bucket_id, name COLLATE "C") WHERE archived_at IS NULL`. When the hosted version moves (Storage log `appVersion`), move the pin in a PR.

## Consequences
- A **forgotten** filter in worker SQL reads or writes nothing. The worker still can't touch orgs, memberships or admin tables. Only `private.claim_job` crosses orgs, and it returns ids and the token only.
- A **compromised** worker is cross-tenant within its grants, and on dev it holds the secret key (P4). That's the reason for the pilot gates.
- A crash costs up to the lease (25 min) of delay for that job. A stale run can't overwrite a reclaimed run's work (fencing). Billed calls already stored aren't lost or repeated (ADR 0014).
- `llm_timeout` and the other final codes need a person, never a silent retry (M1-COST).
- New Railway variables must be in place before `EXTRACTION_ENABLED` is turned on. With the default off, a deploy that lands first does nothing.
- The pilot can't start while the worker holds the secret key (P4), nor while one org can starve the others (P5).
- Stale `awaiting_upload` rows, and objects without a confirmed row, accumulate slowly until M1-ORPHANS. They are never extracted.
