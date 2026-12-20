# 0014 — Extraction persistence, status lifecycle and the `llm_calls` table

## Context
SPEC §6 lists `documents`, `extractions` and `jobs` with their key columns. CLAUDE.md requires `prompt_version`, model, latency and cost to be stored per call. M1's acceptance criterion 2 asks for one row per provider call, the schema retry included.

What the engine hands over (as built on `m1/engine` @ `8b6f1ba`, checked 2026-12-07):
- **`ExtractionResult`** (`app/extraction/extract.py`): `status` (`extracted` | `failed`), `extraction` (`po_extraction.v1` or None), `error_code` (`schema_validation_failed` | `llm_refusal` | `llm_truncated`), `warnings` (with bounded `details`, ADR 0012/0016), `calls` (every billed `RecordedCall(purpose, attempt, result)` in order, `purpose` = `extract` | `map_columns`, `attempt` 1 or 2; ADR 0011 PR 5 note), `prompt_version`, `prompt_sha256`, `grounding_checked`, `sources` (the spreadsheet cell of each header fact).
- **`LLMResult`** (`app/llm/types.py`): `outcome` (`ok` | `invalid_output` | `refusal` | `truncated`), `raw_output` as **text** (it may not be valid JSON), `parsed`, sanitized `validation_errors`, `provider`, `model`, `provider_request_id`, `stop_reason`, `latency_ms`, `input_tokens`, `output_tokens`, `cost_usd` (None for an unpriced model), `retries_taken`.
- A transport failure raises `ExtractionCallError` carrying the calls made before it (ADR 0011).

Owner decisions:
- 2026-11-14: Q3 (no orders in M1), Q10 (duplicates), Q11 (cost guard), Q17 (`not_a_po`), Q18 (who reads what).
- 2026-12-07 (`docs/plans/m1.md`): OD7, OD11, OD12, OD13, OD14, OD18, OD19, and after the `sec`/`qa` reviews OD20 (upload order), OD21, OD22 (status triggers), OD23 (cost columns), OD25.
- Follow-ups D3, M1-COST, M1-SHEET-STORE, M3-SOURCE.

## Decision

### Tables (PR 10)
Common to every table:
- `org_id uuid not null` → `public.organizations` on delete cascade;
- RLS enabled and forced;
- explicit grants (ADR 0004);
- **`unique (org_id, id)`**, so children reference their parent **with the org in the key**: composite FKs `(org_id, document_id) → documents`, `(org_id, job_id) → jobs`, `(org_id, extraction_id) → extractions` (`sec` M2). A row can't point at another org's parent; pgTAP checks that a cross-org reference is refused.

- **`public.documents`**
  - From SPEC: `id` (`gen_random_uuid()`, created by `register_document`), `source` (`upload` | `email`; M1 writes `upload`), `storage_path` (built by the function), `mime` (one of the six types of ADR 0013), `sha256` (64 lower-case hex), `sender_email` (null for uploads; M6), `received_at` (server time), `status` (`awaiting_upload` | `received` | `extracting` | `extracted` | `failed`).
  - Added: `original_filename` (≤ 255 characters, no control characters; display only, never logged), `size_bytes` (declared by the API), `page_count`, `uploaded_by` (→ `auth.users`, on delete set null), `error_code`, `created_at`, `updated_at`.
  - **Unique `(org_id, sha256)`** (Q10). A second org's same file is not a duplicate.
  - Checks:
    - `(status = 'failed') = (error_code is not null) or (status = 'extracting' and error_code = 'spend_limit_reached')`. A failed document always has a code. Any other status has none, except an `extracting` document waiting out the spend cap, whose code is cleared when its next run starts (below; tested);
    - `error_code ~ '^[a-z_]{1,64}$'` (`sec` N8).
- **`public.jobs`**
  - From SPEC: `id`, `type` (`extract_document`), `status` (`queued` | `running` | `succeeded` | `failed`), `attempts`, `run_after`, `locked_at`, `last_error` (a code, `^[a-z_]{1,64}$`).
  - Added: `document_id` (composite FK), `max_attempts` (3), `locked_by` (`^[a-z0-9-]{1,64}$`), `lock_token` uuid (the fencing token, a new `gen_random_uuid()` per claim; set only by `claim_job`, ADR 0013), `created_at`, `updated_at`.
  - Check: `attempts between 0 and max_attempts`.
  - **Partial unique index** `(document_id) where status in ('queued', 'running')`: at most one live job per document (pgTAP in PR 10).
  - **`payload` is dropped** (`sec` L8): the only job type needs only `document_id`, which is a typed column. So there is no free-form jsonb that could ever carry content.
- **`public.extractions`**: one row per run that reached the model.
  - From SPEC: `id`, `document_id`, `model`, `prompt_version`, `raw_output`, `parsed` jsonb, `latency_ms`, `cost_usd`, `created_at`.
  - Added: `job_id`, `status` (`running` | `succeeded` | `failed`), `schema_version`, `prompt_sha256`, `error_code`, `validation_errors` jsonb, `input_tokens`, `output_tokens`, `warnings` jsonb (codes, paths and `details`, unchanged from `ExtractionResult`, ADR 0016), `sources` jsonb, `grounding_checked`, `parse_path`, `finished_at`, `updated_at`.
    - `validation_errors` is sanitized: path, type, fixed message. Its paths can hold model-invented key names (`extra_forbidden`), bounded to 64 characters per segment and escaped by `app/llm/client.py` (ADR 0010).
  - **`raw_output` is `text`, not `jsonb`:** an invalid or truncated answer isn't always JSON, and it is exactly what must be kept. It is the final call's output (OD12).
  - `latency_ms`, tokens and `cost_usd` are sums over the run's `llm_calls`. **`cost_usd` is null if any call's cost is null** (an unpriced model), never a partial sum. Tokens are always summed.
  - Checks: `(status = 'failed') = (error_code is not null)` and `error_code ~ '^[a-z_]{1,64}$'` (`sec` N8).
  - **Partial unique indexes:** `(document_id) where status = 'succeeded'` and `(document_id) where status = 'running'`. One success and one live run per document at most (`qa` blocker 3).
  - **Columns the worker may UPDATE** (exact list): `status`, `error_code`, `model`, `schema_version`, `prompt_version`, `prompt_sha256`, `raw_output`, `parsed`, `validation_errors`, `warnings`, `sources`, `grounding_checked`, `latency_ms`, `input_tokens`, `output_tokens`, `cost_usd`, `finished_at`, `updated_at`.
  - **Columns it may INSERT:** `org_id`, `document_id`, `job_id`, `status` (`running` only, by the trigger below), `parse_path`. So `parse_path` is fixed at creation.
- **`public.llm_calls`**: one row per provider call, the schema retry and the spreadsheet mapping call included.
  - Columns: `id`, `extraction_id` (composite FK), `purpose` (`extract` | `map_columns`), `attempt` (1 | 2), `provider`, `model`, `prompt_version`, `prompt_sha256`, `outcome` (`ok` | `invalid_output` | `refusal` | `truncated` | `transport_error`), `error_code`, `stop_reason`, `latency_ms`, `input_tokens`, `output_tokens` (null when the provider gave no usage), `retries_taken`, `cost_usd` (nullable), `reserve_usd` (**not null**: the reserve computed before the call, below), `fenced` (boolean, default false: written by a run that had lost its fence, ADR 0013), `provider_request_id`, `raw_output` text (admins and owners only), `validation_error_count`, `created_at`.
  - Checks: `(outcome = 'transport_error') = (error_code is not null)` and `error_code ~ '^[a-z_]{1,64}$'`.
  - A transport failure gets its own row (`transport_error`, usage null), because an `llm_timeout` may have been billed (ADR 0011).

### Deviations from SPEC §6: **approved by the owner on 2026-12-07** (OD11, OD12, OD13, OD25)
1. **The new table `llm_calls`.** SPEC §6 keeps model, latency and cost on `extractions` only. That can't express the schema retry or the spreadsheet mapping call as separate paid calls.
2. **`extractions.raw_output` is `text`**, not `jsonb` (above).
3. **`jobs.payload` is dropped**; `jobs.document_id` replaces it (above).
4. **Extra columns and statuses:** columns on `documents`, `jobs` and `extractions` (listed above), and the document status `awaiting_upload` (OD20). Every other SPEC column keeps its meaning.
5. **The parse is stored** as a storage object `<org_id>/<document_id>/parse.v1.json` (OD13, ADR 0013), path in `extractions.parse_path`. The worker writes it after parsing and before the first call. It holds:
   - the document's `sha256`;
   - the text the model read (text layer, email body, or the visible spreadsheet cells the mapping read);
   - the page count;
   - the input warnings with their `details`.

   Page images are not stored: M3 renders the original. This is what M3-SOURCE shows next to the extraction. On a later run (`qa` 13): if the object exists and its `sha256` equals the document's, the worker keeps it; otherwise it overwrites it with the worker's key. Tested.

SPEC §6 gets a pointer to this ADR in the same PR that builds the tables (PR 10).

### Who reads and writes what (Q18, D3, OD21, OD23)
- **New helper `private.user_org_ids(p_roles text[] default null)`:**
  - set-returning, `SECURITY DEFINER`, `stable`, `set search_path = ''`;
  - returns the caller's org ids, optionally only those where the caller has one of `p_roles`;
  - EXECUTE for `authenticated` only.

  Every new policy for `authenticated` uses `org_id in (select private.user_org_ids(...))`, evaluated once per statement, not once per row. **Closes D3** (orders and lines use it from M2).
- **Every policy states both clauses** (`USING` and `WITH CHECK`) where the command has them (`qa` 10). A read-only policy is `FOR SELECT … USING (…)`.
- **Members** (`reviewer`+; every org role is) SELECT their orgs' `documents` and `extractions`. On `documents`, an `awaiting_upload` row is visible **only to its uploader** (`status <> 'awaiting_upload' or uploaded_by = (select auth.uid())`, `sec` N1). Another member's pending upload is neither listed nor usable by anyone else; the storage policy's `EXISTS` sees the same rows. On `extractions` they get column-level SELECT on everything **except `raw_output`, `cost_usd`, `input_tokens` and `output_tokens`** (OD23). On `documents`, see "Member columns on documents" below.
- **Member columns on documents** (whole-diff `sec` L-3, owner decision 2026-12-20, migration `20261220132104_documents_member_columns`, pgTAP 20). PR 10 granted SELECT on the whole table, so through the Data API a member could read what the API never returns. They now get a column list: `id, org_id, source, mime, size_bytes, original_filename, page_count, uploaded_by, status, error_code, received_at, created_at, updated_at`. The withheld columns are:
  - **`sha256`**: a content fingerprint. Filtering on it is refused too, so nobody can confirm a guess of a file's content.
  - **`storage_path`**: not needed by members. It isn't secret: it is always `<org_id>/<id>/original`, built from two granted columns.
  - **`sender_email`**: personal data (M6).

  **`uploaded_by` stays readable, accepted by the owner.** Both storage policies (`documents_insert_own_pending`, `documents_select_own_pending`) read it in a subquery that runs as the uploading user. Revoking it refused every upload (checked locally: `permission denied for table documents`). So a member can see who uploaded a document in their own org. Hiding it would need a `SECURITY DEFINER` lookup in both storage policies.

  Not affected:
  - the table's own policy, because only the columns a query names are checked;
  - the definer functions, which run as `postgres`;
  - `po_worker`, which has its own column grants (ADR 0013).

  A new column on `documents` is invisible to members until it is granted.
- **Admins and owners** also SELECT `llm_calls` (policy with `user_org_ids(array['owner','admin'])`). Costs, tokens and the final call's raw output are readable there. Column grants can't depend on the org role, so this is how Q18 and OD23 are kept without a view.
- **`jobs`** is granted to no client role at all. Members see the document's status instead.
- **No client INSERT, UPDATE or DELETE** on any of the four tables. The API writes only through `private.register_document` and `private.confirm_upload` (below). An operator re-runs a failed document only through `private.admin_rerun_document` (below). The worker writes as `po_worker` (ADR 0013). Later API writes get their own functions.
- **Storage:** members get **no SELECT** on `storage.objects` in M1 (OD21), except the uploader reading back their own pending object (PR 13, `documents_select_own_pending`, ADR 0013). M3 decides how reviewers view originals (Follow-up M3-SIGNED-URLS).

### Upload: `private.register_document` and `private.confirm_upload` (OD7, OD20)
The upload API (PR 13):
1. streams the file, checks size and magic bytes, derives the MIME from the detected kind and computes the SHA-256;
2. calls **`register_document`** in a short transaction as `authenticated`;
3. if the result is `awaiting_upload`, uploads the object to that document's path with the caller's JWT (`x-upsert: false`). An "already exists" answer is accepted only for a resumed upload by the same user (the storage policy and `register_document` only resume the caller's own pending document); `confirm_upload` then checks the object's owner (`sec` N1);
4. calls **`confirm_upload`**.

A refusal in step 2 means nothing was uploaded, so no orphan object.

**SQLSTATEs** (`qa` N6, round 4 item 5). Every fixed error these functions raise uses a **dedicated `P0xxx` code**, never a native SQLSTATE. The service maps them like `app/services/orgs.py`'s `_SQLSTATE_ERRORS`:

| SQLSTATE | Message (fixed) | Raised by | API / tool |
|---|---|---|---|
| `P0400` | `invalid input` | `register_document`, `admin_rerun_document` (bounds of actor/reason), `claim_job` (worker id, null lease; PR 11) | 422 (`claim_job`: the worker's bug) |
| `P0403` | `not authorized` | `register_document`, `confirm_upload` | 404 |
| `P0409` | `upload missing` | `confirm_upload` | 409, retryable |
| `P0422` | `not rerunnable` | `admin_rerun_document` | operator tool message |
| `P0425` | `requires READ COMMITTED` | all three, and `claim_job` (PR 11) | 500 (our bug) |
| `P0429` | `daily limit reached` | `register_document` | 429 |

"Upload in progress" is not an error: `register_document` returns it as a result, and the API answers 409 (below). **Any native SQLSTATE** (`42501` from a revoked grant, `22023`, `53400`, `55000`, …) is unmapped and gives 500, never a 404 or 4xx that would hide a bug. A pytest per mapped code checks that a native error with the "same" meaning gives 500.

**`private.register_document(p_org_id uuid, p_sha256 text, p_mime text, p_size_bytes bigint, p_original_filename text, p_daily_limit integer)`**
- Returns `(document_id uuid, duplicate boolean, status text, error_code text)`. Order of checks:
  1. **Caller:** `auth.uid()` not null and the caller isn't anonymous, else `P0403` `not authorized`. Then `private.has_org_role(p_org_id, array['owner','admin','reviewer'])`, else **the same `P0403`**: a non-member and a nonexistent org get identical errors (the API answers 404 for both, ADR 0003).
  2. **Inputs**, else `P0400` `invalid input` (one fixed message, never echoing a value):
     - `p_sha256` is 64 lower-case hex;
     - `p_mime` is one of the six types;
     - `1 ≤ p_size_bytes ≤ 20971520`;
     - the filename is non-empty, at most 255 characters, with no control characters;
     - `p_daily_limit` is not null and ≥ 1.
  3. **Isolation:** not READ COMMITTED → `P0425` (same reason as `create_organization`, ADR 0004).
  4. **Lock the org row** (`for no key update`, the lock order of ADR 0003; no advisory lock, so D11 stays open).
  5. **Duplicate first (Q10, OD19):** an existing `(org_id, sha256)` row is returned before the cap is checked, with no new row, no job and no charge:
     - status `awaiting_upload` **uploaded by the caller**: `duplicate = false`, so the API resumes the upload to the same path;
     - status `awaiting_upload` **uploaded by another member, created less than 1 hour ago** (**3 hours, measured on `updated_at`, as built in PR 10**: see "PR 10 as built"): `duplicate = true` with status `awaiting_upload`. The API answers **409 "upload in progress"**. The caller can't upload into it (storage policy);
     - status `awaiting_upload` **uploaded by another member, 1 hour old or more** (3 hours, as built): **taken over only if no `storage.objects` row exists at its path** (read by the definer, as in `confirm_upload`): `uploaded_by := caller`, `duplicate = false`, and the caller resumes. If the first member's object is already there, the row is not taken over: 409 "upload in progress" as below 1 hour (3 hours as built), until the first member confirms or M1-ORPHANS removes the row and object (so a takeover never starts while the first member's object exists; a slow signed upload that completes after a takeover can still leave a stuck `P0409`, narrowed but not closed, see "PR 10 as built"). pgTAP: an old pending row with no object is taken over; with an object it is not;
     - pgTAP (PR 10) and integration (PR 13) for the three `awaiting_upload` cases;
     - any other status: `duplicate = true` with its `status` and `error_code` (a failed document shows its error).
  6. **Daily cap (Q11, OD14):** count the org's documents with `created_at >= (date_trunc('day', now() at time zone 'utc') at time zone 'utc')`, every status **including `awaiting_upload`**. At or above `least(p_daily_limit, 1000)`, raise `P0429` `daily limit reached` (API: 429).
     - The API passes `EXTRACTION_DAILY_LIMIT_PER_ORG` (200 on dev).
     - **The 1000 ceiling is the only bound the database puts on that value** (`sec` L9). A larger value from the API is cut to it.
     - Tests at 23:59:59 and 00:00:00 UTC.
  7. **Insert** the document with status `awaiting_upload`, a new id, and `storage_path` built **inside** the function as `<org_id>/<id>/original`. No job yet.

**`private.confirm_upload(p_org_id uuid, p_document_id uuid)`**
- Returns `(document_id uuid, status text, error_code text)`.
- Same caller checks, plus **the caller must be the document's `uploaded_by`** (`sec` N5). All refusals are the same `P0403`, identical for a nonexistent document. Then the isolation check.
- Then it locks the document row:
  - **already past `awaiting_upload`** → returns the current status unchanged (an idempotent retry);
  - **no object at `storage_path`** in bucket `documents`, **or its owner doesn't match** (`owner_id = uploaded_by::text` is false; `owner_id` is `text`) (`sec` N1), **or its `metadata` lacks `size` or `mimetype`** (`sec` N4) → `P0409` `upload missing`. The document stays `awaiting_upload` and the API may retry.
  - **re-checks size and type** from `storage.objects.metadata`: `size` ≤ 20971520 and equal to `size_bytes`; `mimetype` equal to `mime` and one of the six types. **Only present, non-matching values** make the document `failed` with `upload_mismatch`, returned and committed, not raised.
    - `mimetype` is the Content-Type the uploader sent: a consistency check only. The worker's SHA-256 comparison and the parse child's magic-byte detection are the real checks (ADR 0013).
  - **otherwise:** the document becomes `received` and its job is inserted `queued` in the same transaction.
- **PR 13 tests** (`qa` N8):
  - `P0409`, then a retry that succeeds;
  - `upload_mismatch` (declared size ≠ object size);
  - an idempotent confirm on a `received` document;
  - a resumed upload answered "already exists", then a confirm that succeeds;
  - a second member uploading to the first member's pending path is refused (also pgTAP, `sec` N1).
- Whether a `SECURITY DEFINER` function owned by `postgres` can read `storage.objects` on the hosted project is **verified in PR 10** (locally and on `po-agent-dev` in 16b). This check is what covers the case where the storage INSERT policy can't see the metadata (ADR 0013, OD20 caveat).

**Hardening of both functions (required; each item has a pgTAP test in PR 10):**
- `SECURITY DEFINER`, owned by `postgres`, with a fixed **`set search_path = ''`**. Every name inside is schema-qualified (`public.documents`, `storage.objects`, `private.has_org_role`, `auth.uid()`, `pg_catalog.now()`).
- **`REVOKE ALL ON FUNCTION … FROM PUBLIC, anon, authenticated, service_role, po_api`**, then **`GRANT EXECUTE … TO authenticated` only**: the API's transactions switch to `authenticated` (ADR 0003), and no other role needs it. `po_worker` doesn't exist yet in PR 10, so it isn't in the list. PR 11's guard checks that it can execute nothing but `claim_job` (ADR 0013).
- They live in `private`, which the Data API doesn't expose (`supabase/config.toml` `[api] schemas = ["public", "graphql_public"]`), so a browser can't call them through PostgREST. A test pins that `private` stays unexposed.
- **pgTAP pins the owner of every definer function as `postgres`**: `register_document`, `confirm_upload`, `admin_rerun_document`, `user_org_ids` in PR 10; `claim_job` in PR 11.
- **SQLSTATEs and messages are fixed and enumerated** (table above): `P0400`, `P0403`, `P0409`, `P0425`, `P0429` (and `P0422` for the re-run). Each has a pgTAP test, as do duplicates in the same org, the same file in another org (not a duplicate), and a cap that counts `awaiting_upload` rows.
- **`sec` reviews both functions specifically in PR 10**, apart from the rest of the migration.
- The six MIME types and 20971520 bytes are the constants of `app/extraction/inputs/limits.py`; a pytest compares the migration with them (`qa` 7).

### Operator re-run: `private.admin_rerun_document` (`qa` N3)
- `private.admin_rerun_document(p_document_id uuid, p_actor text, p_reason text)`:
  - `SECURITY DEFINER`, `set search_path = ''`;
  - **no EXECUTE for any client role**: revoked from `PUBLIC`, `anon`, `authenticated`, `service_role`, `po_api` (and `po_worker` from PR 11). Only its owner `postgres` runs it, through an operator tool over the admin connection, like `set_api_role_password`. It isn't called through the Data API.
- It is **the only actor** for document `failed → received`.
- **It refuses** with `P0422` `not rerunnable` (one fixed message) when:
  - the document's status isn't `failed`;
  - its `error_code` is `upload_mismatch` (the file itself is wrong: upload it again instead);
  - the document already has a `queued` or `running` job.

  `p_actor` and `p_reason` must fit the audit table's own checks (actor 1–200 characters, reason 3–500 after trimming), else `P0400`.
- Otherwise, in one transaction it:
  - sets the document `received` and **clears `error_code`**;
  - inserts a new `queued` job;
  - leaves the old extraction `failed`;
  - writes a `private.admin_audit_log` row (actor, reason, org, document). The table's action check gains `rerun_document` in a new migration.
- pgTAP, one case each: success, not `failed`, `upload_mismatch`, a live job, actor or reason out of bounds, grants (PR 10); no `po_worker` EXECUTE (PR 11). Tool and runbook in PR 16a.

### Status lifecycle (OD22)
Service code drives the transitions. A **`BEFORE UPDATE` trigger on each status column** (`documents.status`, `jobs.status`, `extractions.status`) **refuses any from/to pair not in this table** (`sec` N7, `qa` N4):
- It checks only when `new.status IS DISTINCT FROM old.status`, so updating another column (for example `page_count` on an `extracting` document) passes.
- **It checks the pair and the role** (`sec` ruling, round 4). `postgres` (the definer functions and the operator) may make any listed pair. `po_worker` may make only the pairs whose actor is "the worker", and never with `error_code` `lease_expired` or `upload_mismatch`. Any other role may make none.
  - The worker pairs are:
    - document `received → extracting`, `extracting → extracted`, `extracting → failed`, `received → failed`;
    - job `running → queued`, `running → succeeded`, `running → failed`;
    - extraction `running → succeeded`, `running → failed`.
  - The trigger is `SECURITY INVOKER`, so `current_user` is `postgres` inside a definer function and `po_worker` in the worker's own statements.
- **`BEFORE INSERT` pins the initial status and the role:**
  - `documents` and `jobs` only when `current_user = 'postgres'` (the definer functions);
  - `extractions` and `llm_calls` only when `current_user = 'po_worker'`.
- The trigger functions are `SECURITY INVOKER` with `set search_path = ''`.
- No path, the operator re-run included, ever disables a trigger.

pgTAP tests every allowed pair and refused ones per table, for example `extracted → received`, and that a `page_count` update on an `extracting` document passes (PR 10 for the API, worker and re-run paths). **PR 11:** as `po_worker`, `failed → received`, `awaiting_upload → received`, `awaiting_upload → failed` and job `queued → running` are refused, while the same pairs through the definer functions pass; `claim_job` paths.

| Entity | From → To | Actor, when |
|---|---|---|
| document | (insert) → `awaiting_upload` | `register_document` |
| document | `awaiting_upload` → `received` | `confirm_upload`, object checked; job inserted |
| document | `awaiting_upload` → `failed` | `confirm_upload`, `upload_mismatch` (set only by `confirm_upload`, never by the worker) |
| document | `received` → `extracting` | **the worker's first fenced transaction after the claim** (start of a run); clears `error_code` |
| document | `extracting` → `extracted` | the worker: extraction `succeeded`, including `not_a_po` with no lines (Q17) |
| document | `extracting` → `failed` | the worker: a final code, or the third transient failure (with the last transient code) |
| document | `received` → `failed` | the worker: the third transient failure before any run started (`qa` N5) |
| document | `received` / `extracting` → `failed` | **`claim_job`**: `lease_expired` after the last attempt |
| document | `failed` → `received` | **only `private.admin_rerun_document`** (operator, audited) |
| job | (insert) → `queued` | `confirm_upload`, or `admin_rerun_document` |
| job | `queued` → `running` | `claim_job` |
| job | `running` → `running` | **`claim_job`, expired lease reclaimed** (`attempts` + 1, new `lock_token`). A same-status update, so the trigger doesn't check it; listed for completeness |
| job | `running` → `queued` | the worker: transient (counts), configuration or deferred requeue (`attempts − 1`, ADR 0013) |
| job | `running` → `succeeded` / `failed` | the worker, end of the run |
| job | `running` → `failed` | **`claim_job`**: `lease_expired` |
| extraction | (insert) → `running` | the worker, after the parse is stored and the spend check passed |
| extraction | `running` → `succeeded` | the worker, end of the run |
| extraction | `running` → `failed` | **the run itself**, whenever it ends without a result after its extraction row exists, any class (final, transient, configuration, deferred), with the run's code, in the same fenced transaction as its job update; or **`claim_job`** with `lease_expired`, when it reclaims the job of a stale run (in the claim transaction) or sweeps an exhausted one |

- **General rule (`qa` N1):** a run that ends without a result after its extraction row exists marks that extraction `failed` with the run's code, in the same fenced transaction as the job update. A fenced-out run writes nothing (only the `llm_calls` row of a call that already returned, `fenced = true`). **`claim_job` marks the stale run's `running` extraction `failed` / `lease_expired` when it reclaims the job.** The worker itself may never write `lease_expired` (the trigger's role rule), so this moved from "the reclaiming run" into the claim. PR 14 test: a transient error on call 1 leaves a `failed` extraction, and the next run creates a new one that succeeds.
- `extracting → extracting` (a later run's start, or a deferral setting `spend_limit_reached`) changes only `error_code`, not the status. The trigger doesn't check it.
- `extracted` (documents), `succeeded` and `failed` (jobs, extractions) are final in M1. Document `failed` is final except through the audited operator re-run.
- An `awaiting_upload` row that is never confirmed stays as it is. It counts toward the daily cap, is never extracted, and is swept with orphan objects by Follow-up M1-ORPHANS.
- Re-running a failed document is an operator action in M1 (`admin_rerun_document`, runbook in PR 16a). Self-service comes with M3 (Follow-up M3-RERUN).
- No `orders`/`order_lines` rows in M1 (Q3). M2 creates them from `extractions`.
- Every worker status or result write is **fenced** by the job's `lock_token` (ADR 0013). A stale run writes nothing except the `llm_calls` row of an already-returned call.

### Billed calls and the spend cap (OD11, OD14, M1-COST)
- **The spend cap is checked before the extraction row is created.** A run deferred at start leaves no extraction. Then before every call, the schema retry included. A run that ends without a result leaves its extraction `failed` with its code (the general rule above).
- **Spend:** the sum, over the org's `llm_calls` since UTC midnight, of `coalesce(cost_usd, reserve_usd) + retries_taken × reserve_usd`, the same charge as the evals' `BudgetedClient`. A call is refused when `spent + reserve(next call) > EXTRACTION_DAILY_COST_LIMIT_USD` (about $5 on dev).
  - The reserve (the model's highest price tier × the request's tokens and max output tokens) moves from `evals/live.py` into `app/llm/pricing.py` in PR 14, so `app/` doesn't import `evals`, and both use one function.
  - An unpriced model is refused as `llm_config` before any call, because the cap couldn't be enforced.
  - The Anthropic workspace limit stays the hard backstop.
- **Each call's row is written as the call returns** (or raises: `transport_error`), in its own short transaction, by a persisting wrapper around `LLMClient` (the same pattern as `BudgetedClient`).
  - A crash after a paid call still leaves its row. `purpose` comes from the request's prompt name; `attempt` is counted per purpose.
  - The row is written **even if the run has lost its fence meanwhile** (`sec` N2): org-scoped by `po.worker_org_id`, referencing the run's own extraction, `fenced = true`. Only status and result writes are fenced.
  - PR 14 test: a stale run's paid call counts in the org's spend sum.
- **Settings** (tests in PR 14):
  - `EXTRACTION_DAILY_COST_LIMIT_USD` is required when `EXTRACTION_ENABLED=true`;
  - the API refuses to start outside `APP_ENV=local` without `EXTRACTION_DAILY_LIMIT_PER_ORG`;
  - `EXTRACTION_ENABLED` defaults to false (ADR 0013).

### What is stored with the extraction (M1-SHEET-STORE)
- `warnings` (with `details`) and `sources` are stored unchanged. `grounding_checked` is stored too, so "no warnings" never reads as "checked".
- One warning of each code from ADR 0016, and a sheet warning with `details`, are round-tripped by a PR 14 test.
- The worker passes the parser's warnings through `extract_parsed`, which already forwards `ParsedDocument.warnings` to `extract_spreadsheet`. PR 14's test fails if they are dropped (M1-SHEET-INPUTWARN).

### Logging
- Ids, statuses, codes, counts, tokens, latency and cost only.
- Never: a filename, a SHA-256, `raw_output`, `parsed`, a warning's `details`, parse text, or **a Storage API response body** (it can echo the path or our request).
- PR 13 and PR 14 each have a log test that runs the upload and a worker run with a canary filename, a canary file whose SHA-256 is known, and canary document text, and asserts none of the three appears in any log line (R5).

### PR 10 as built (2026-12-08)
Owner decisions Q-PR10-1…19 (`docs/plans/m1-pr10.md`) and the owner's choices on the PR 10 `sec`/`qa` reviews. Where this section differs from the text above, this section wins.
- **Takeover age: 3 hours, measured on `updated_at`** (Q-PR10-8, `sec` M1 option (a)). The takeover sets `updated_at`, so the new uploader gets the full 3 hours and a third member can't take the row over at once. Together with a **45-minute signing window** (`sec` delta M-A): the storage INSERT policy accepts the uploader only while `updated_at` is under 45 minutes old, and `register_document` refreshes `updated_at` when the uploader resumes their own pending row. 45 minutes + the 2-hour signed-upload lifetime + the upload stays under 3 hours, so no token can still start an upload after the uploader's claim ends. This **narrows** `sec` M1; it does not close it: a slow transfer that started in time can still complete after a takeover (ADR 0013 → "PR 10 verification", residual L-2). A null `uploaded_by` (user deleted) counts as another member.
- **Caller check, both functions** (`sec` L2, delta L-A): besides `auth.uid()` not null, the functions read `request.jwt.claims` themselves (not through `auth.jwt()`, which also accepts the legacy `request.jwt.claim`): the claims must exist, their `sub` must equal `auth.uid()`, and `is_anonymous` must be exactly `'false'` (anything else is refused, fail closed); else the same `P0403`. A session with only the legacy settings is refused.
- **Definer bodies qualify type names** (`pg_catalog.uuid`, `pg_catalog.text`, `pg_catalog.jsonb`, `sec` L1): with `search_path = ''`, `pg_temp` is still searched first for types, and `authenticated` holds TEMP. pgTAP 13 scans for unqualified names.
- **Status guards also fire on `error_code` / `last_error`** (Q-PR10-9): `po_worker` can't write `lease_expired` or `upload_mismatch` even without a status change.
- **Trigger errors use native codes** (bug-only paths, so the API answers 500): a pair not in the table `23514` "status transition not allowed"; wrong role or a forbidden code `42501` "status change not allowed for this role"; an insert by the wrong role `42501` "insert not allowed for this role"; a bad initial state `23514` "invalid initial state".
- **`confirm_upload`** re-checks `uploaded_by` after the row lock (a takeover may have committed in between). A JSON `null` `size` or `mimetype` counts as missing (`P0409`); a present non-numeric `size` is `upload_mismatch` (Q-PR10-19).
- **Constraints left open above** (Q-PR10-18): `max_attempts` default 3, 1–10; `page_count` null or ≥ 1; tokens, latency, costs, `reserve_usd`, `retries_taken`, `validation_error_count` ≥ 0; `prompt_sha256` 64 hex or null; `run_after` default `now()`; `received_at` = registration time (Q-PR10-13); `extractions.parse_path` not null; `llm_calls.latency_ms` nullable.
- **Foreign keys** between the four tables are `NO ACTION` (Q-PR10-12): billing rows can't be deleted from under a document; deleting the org removes the whole chain. **No `service_role` grant** on the four tables (Q-PR10-11).
- **Extra indexes:** `documents(org_id, created_at)` (daily cap), `llm_calls(org_id, created_at)` (spend sum), one per composite FK.
- **`admin_rerun_document`** returns `(document_id, job_id)`; a nonexistent document is `P0422`; the document id goes in the audit row's `details` (Q-PR10-14).
- **For PR 13** (`sec`): the 409 "upload in progress" for another member's pending row must not return that row's id (`sec` L3); the "native SQLSTATE → 500" pytest per code moves there (Q-PR10-7); a substituted object behind a resumed upload is never extracted (`sec` M2, test in PR 13/14).

### PR 13 as built (2026-12-15)
Plan `docs/plans/m1-pr13.md`. Where this section differs from the text above, this section wins.
- **`confirm_upload(p_org_id, p_document_id, p_object_sha256)`** replaces the 2-arg function (dropped; nothing hosted had it, OD1). The hash is the SHA-256 of the bytes known to be at the path: the API's own hash after a fresh upload (storage is insert-only), or the hash of the object read back as the caller after "already exists". A malformed hash is `P0400`, checked after the caller and role checks (a non-member still gets `P0403`). A hash differing from `documents.sha256` is checked after size and type and ends `failed` / `upload_mismatch` with no job (`sec` M2). A document already past `awaiting_upload` is returned unchanged whatever hash is passed.
- **API mapping.** `P0400` → 422 `invalid_request`; `P0403` → 404 `organization_not_found` (register) / `document_not_found`; `P0409` → 409 `upload_incomplete` (Retry-After 2); `P0429` → 429 `daily_limit_reached` (Retry-After to the next UTC midnight); `P0425` and every native SQLSTATE → 500 `internal_error`, only the SQLSTATE logged. Another member's pending upload → 409 `upload_in_progress`, body `{"detail": "upload_in_progress"}` only (`sec` L3). A duplicate → 200 with the existing document and `duplicate: true`.
- **Upload limits.** 20 MB file (413 `file_too_large`, refused on `Content-Length` or as the running count passes the cap); one `file` part; filename strict UTF-8, last segment, NFC, 1–255 characters, no Cc / Cf / Zl / Zp (422 `invalid_filename`); the type from the bytes only (415 with the detection code); the whole body within 120 s, no gap over 10 s, and after a 10 s grace at least 16 KiB/s on average (408 `upload_timeout`); 4 uploads per API process and 2 per user (503 `busy`, Retry-After 2). Accepted residual (`sec` fix pass, Low): type detection runs in a worker thread; if a request task were cancelled its slot would be released while the thread finishes, so slots wouldn't bound that thread's memory. Starlette/uvicorn don't cancel handlers on client disconnect, so this doesn't happen today.
- **Logging.** Ids, status, codes, sizes, SQLSTATE, the storage status. Never the filename, the bytes, their SHA-256, the storage body or the JWT (canary tests, unit and integration).
- **Open:** re-uploading the real file after `upload_mismatch` is impossible today (Follow-up M1-REUPLOAD-AFTER-MISMATCH).

### PR 14 as built (2026-12-15)
Plan `docs/plans/m1-pr14.md`. Where this section differs from the text above, this section wins.
- **Order of a run** (`app/worker/steps/extract_document.py`):
  1. read the document; if a `succeeded` extraction exists, only mark the document `extracted` (idempotency);
  2. download and prove the original;
  3. parse in the child (an input code is final, with no extraction);
  4. keep or write `parse.v1.json`;
  5. extract through the persisting client.

  The salt is drawn by `extract_po` only after the parse (M1-SALT-WORKER). A fixed salt is refused when the step is built, and `app/worker` never imports `evals` (AST test).
- **`parse.v1`** (`app/extraction/parse_record.py`):
  - canonical JSON (sorted keys, UTF-8) of `schema`, `sha256`, `kind`, `page_count`, `text`, `table` (visible cells with sheet row numbers and column letters), `claimed_from`, `claimed_date` and `warnings`;
  - no images and nothing from the model.
  - **Kept** only when the stored bytes equal the new record (canonical JSON, so this is exact; no write: the same object version, tested). **Overwritten** with `x-upsert: true` when it is absent, unreadable or different, including a record of the same file from an older parser (`sec` PR 14 L-4).
- **`documents.page_count`** is set for `pdf`, `png` and `jpeg` only; null for `eml`, `csv` and `xlsx` (Q-PR14-11). It is set with the extraction row.
- **The persisting client** (`app/worker/calls.py`, D4).
  - **Before each call**, in one fenced transaction:
    - stop if the job is no longer ours (nothing is sent);
    - refuse a third call of a purpose (`internal_error`);
    - refuse when `spent + reserve > EXTRACTION_DAILY_COST_LIMIT_USD`. That is `spend_limit_reached`, deferred. Equality passes.
    - on the first call only, insert the extraction and set `page_count` (Q-PR14-4).

    Then commit, and call with no connection checked out (criterion 10, asserted on the real pool).
  - **After the call** (or its `LLMError`), its own transaction writes the `llm_calls` row, with `fenced = true` if the run lost its job meanwhile; the run then stops. Any other end after sending (a cancellation, a bug while reading the answer) writes a `transport_error` / `internal_error` row with cost null, shielded from cancellation, so the whole reserve is charged; a row that can't be written logs `worker.call_row_lost` (job id, class name) and the error is raised (`sec` PR 14 L-1).
  - **`reserve_usd` is the whole call's reserve**, every SDK attempt included: `reserve(request) × (1 + LLM_MAX_RETRIES)` (Q-PR14-3, `app/llm/pricing.py`; `evals/live.py` re-exports it). Input tokens are estimated at 2 ASCII characters a token and one token per UTF-8 byte for every other character, an upper bound for CJK and emoji (`sec` PR 14 L-2).
  - An unpriced model is `llm_config` before anything. `EXTRACTION_DAILY_COST_LIMIT_USD` is a `Decimal`, `0 < x ≤ 50` (Q-PR14-9).
- **Ending a run.**
  - **Success:** the hook writes the extraction `succeeded` (model, prompt, `raw_output`, `parsed`, warnings, sources, `grounding_checked`) and the document `extracted`. Latency, tokens and cost are summed **in SQL** from the run's own `llm_calls` rows, with cost null if any call is unpriced.
  - **Failure with a result** (`schema_validation_failed`, refusal, truncation, or an `LLMError` after billed calls): the hook adds the details and the sanitized `validation_errors`, and the queue sets `failed` with the code.
  - Every hook statement must change exactly one row, else the run ends `internal_error`.
  - The worker's document and extraction transitions, read from its SQL, equal the `po_worker` pairs in the status guards (static test). On the real DB `po_worker` can make exactly those four document moves (dynamic test).
- **Stored JSON (M1-SHEET-STORE, storage part):**
  - `warnings` = `[{code, path, details}]`, where `details` holds `names`, `rows`, `texts`, `hidden_rows`, `hidden_columns`, `count` (or null);
  - `sources` = `[{path, row, column}]`;
  - `validation_errors` = `[{path, type, message}]`.

  One warning of every code round-trips (`app/services/extractions.py`). `ParsedDocument.warnings` reach the pipeline (M1-SHEET-INPUTWARN).
- **`GET /documents/{id}/extraction`** (Q-PR14-7).
  - Returns the document's succeeded extraction, else its newest, read under the caller's RLS **joined to the visible document**. Any member role.
  - 404 `document_not_found` when the document isn't visible (another org, another member's pending upload); 404 `extraction_not_found` when there is none. A stored value that doesn't validate as `po_extraction.v1` is a 500.
  - Never `raw_output`, cost, tokens, `validation_errors`, `prompt_sha256` or `parse_path` (OD23, D2a); costs stay readable by admins through `llm_calls`.
  - `Document` and the extraction carry `error_message`, the fixed sentence for the code (`app/messages.py`, every document code, Q-PR14-8).
- **Logging:** canary tests over success, `source_mismatch`, a storage error body, a parse failure, `schema_validation_failed`, a transport error and a fenced-out run (unit), plus a real run (integration). The filename, the SHA-256, the text, the model output and the storage body appear in no log line.

## Consequences
- Every paid call is attributable to an org, a document and a prompt version, and summable per day. M1-COST's caps read the same table.
- **Members see no raw model output, cost or tokens. Admins and owners see them through `llm_calls`** (OD23).
- A file is registered before it is uploaded. So a refused upload leaves nothing in Storage, and the storage policy only accepts an object for a document the API registered.
- A failed document can't be fixed by uploading the same file again. An operator can re-run it (audited) until M3-RERUN gives members a way. That is the price of Q10's "no second charge".
- `parse.v1.json` is document content in Storage. It follows the original's access rules and retention (SPEC §10, M7).
- Orders, retention and audit rows are not created by M1 (M2, M7, M5).

### PR 12 addition (2026-12-13)
- **A fourth guard, on `jobs.attempts` and the new `jobs.requeues`** (M1-ATTEMPTS, ADR 0013 "PR 12 as built"): as `po_worker` only `attempts − 1` with `requeues + 1` and `running → queued`; `postgres` unrestricted; any other role `42501` "attempts change not allowed for this role". `jobs_insert_guard` also requires `requeues = 0`. A 21st requeue is `23514` (`jobs_requeues_range`).
- **New worker code `requeue_limit_reached`** (final): job and document `failed` when a configuration or deferred outcome finds `requeues = 20`.
