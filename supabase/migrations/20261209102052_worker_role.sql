-- M1 PR 11 (ADR 0013 "Database role po_worker", "Org scoping per transaction"): the worker's
-- own login role, its column grants on the four M1 tables and its org-scoped policies.
--
-- po_worker is cross-tenant by design: the per-transaction setting po.worker_org_id guards
-- against a forgotten filter in our code, not against a compromised worker. Its limits are
-- the grants below: no organizations, memberships, admin or audit tables, no DELETE, no
-- TRUNCATE, and EXECUTE on private.claim_job only (next migration). pgTAP 15 pins all of it.
--
-- No password here: locally supabase/roles.sql sets one; hosted, the owner sets it out of
-- band (set_api_role_password --role po_worker, 16b). Without a password it can't log in.
do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'po_worker') then
    create role po_worker login noinherit nosuperuser nocreatedb nocreaterole nobypassrls noreplication;
  end if;
end;
$$;

-- Member of no role (not authenticated, anon, service_role or po_api): nothing to grant.
alter role po_worker set statement_timeout = '8s';
alter role po_worker set idle_in_transaction_session_timeout = '15s';

-- public: PUBLIC already has USAGE on the local stack (probe W3); stated here so hosted
-- doesn't depend on that default. private: claim_job lives there.
grant usage on schema public to po_worker;
grant usage on schema private to po_worker;

-- ---------------------------------------------------------------------------
-- Column grants, ADR 0013's table exactly (column lists only, ADR 0004).
-- Revoke first: states that nothing else is granted, whatever a default did.
-- ---------------------------------------------------------------------------
revoke all on table public.jobs from po_worker;
revoke all on table public.documents from po_worker;
revoke all on table public.extractions from po_worker;
revoke all on table public.llm_calls from po_worker;

-- jobs: never lock_token, locked_by or locked_at (UPDATE): only claim_job sets them.
grant select (
  id, org_id, document_id, type, status, attempts, max_attempts, run_after, locked_at,
  locked_by, lock_token, last_error
) on table public.jobs to po_worker;
grant update (status, attempts, run_after, last_error, updated_at) on table public.jobs to po_worker;

-- documents: never original_filename or sender_email (PII), nor uploaded_by.
grant select (
  id, org_id, source, storage_path, mime, sha256, size_bytes, page_count, status, error_code
) on table public.documents to po_worker;
grant update (status, error_code, page_count, updated_at) on table public.documents to po_worker;

-- extractions: every column readable; insert the run's row; update only ADR 0014's 18
-- result columns, never id, org_id, document_id, job_id, parse_path or created_at.
grant select (
  id, org_id, document_id, job_id, status, error_code, parse_path, model, schema_version,
  prompt_version, prompt_sha256, raw_output, parsed, validation_errors, warnings, sources,
  grounding_checked, latency_ms, input_tokens, output_tokens, cost_usd, created_at,
  finished_at, updated_at
) on table public.extractions to po_worker;
grant insert (org_id, document_id, job_id, status, parse_path) on table public.extractions to po_worker;
grant update (
  status, error_code, model, schema_version, prompt_version, prompt_sha256, raw_output,
  parsed, validation_errors, warnings, sources, grounding_checked, latency_ms, input_tokens,
  output_tokens, cost_usd, finished_at, updated_at
) on table public.extractions to po_worker;

-- llm_calls: read (idempotency, the spend sum) and insert, fenced included; id and
-- created_at come from their defaults.
grant select (
  id, org_id, extraction_id, purpose, attempt, provider, model, prompt_version, prompt_sha256,
  outcome, error_code, stop_reason, latency_ms, input_tokens, output_tokens, retries_taken,
  cost_usd, reserve_usd, fenced, provider_request_id, raw_output, validation_error_count,
  created_at
) on table public.llm_calls to po_worker;
grant insert (
  org_id, extraction_id, purpose, attempt, provider, model, prompt_version, prompt_sha256,
  outcome, error_code, stop_reason, latency_ms, input_tokens, output_tokens, retries_taken,
  cost_usd, reserve_usd, fenced, provider_request_id, raw_output, validation_error_count
) on table public.llm_calls to po_worker;

-- ---------------------------------------------------------------------------
-- Policies: one per granted command, to po_worker only. Unset or empty setting: null, so
-- `org_id = null` matches nothing (fail closed). Only these policies may mention the
-- setting (pgTAP 15 guard); po_api never sets it. `(select current_setting(...))` reads
-- the setting once per statement, not per row (Supabase advisor auth_rls_initplan), as
-- `(select auth.uid())` does in the member policies.
-- ---------------------------------------------------------------------------
create policy jobs_select_worker
  on public.jobs
  for select
  to po_worker
  using (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy jobs_update_worker
  on public.jobs
  for update
  to po_worker
  using (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid)
  with check (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy documents_select_worker
  on public.documents
  for select
  to po_worker
  using (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy documents_update_worker
  on public.documents
  for update
  to po_worker
  using (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid)
  with check (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy extractions_select_worker
  on public.extractions
  for select
  to po_worker
  using (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy extractions_insert_worker
  on public.extractions
  for insert
  to po_worker
  with check (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy extractions_update_worker
  on public.extractions
  for update
  to po_worker
  using (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid)
  with check (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy llm_calls_select_worker
  on public.llm_calls
  for select
  to po_worker
  using (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

create policy llm_calls_insert_worker
  on public.llm_calls
  for insert
  to po_worker
  with check (org_id = nullif((select pg_catalog.current_setting('po.worker_org_id', true)), '')::uuid);

-- ---------------------------------------------------------------------------
-- Functions: po_worker executes nothing but claim_job. These revokes are no-ops today
-- (nothing was granted); they state the intent next to ADR 0013's "nothing" row.
-- ---------------------------------------------------------------------------
revoke all on function private.admin_rerun_document(uuid, text, text) from po_worker;
revoke all on function private.register_document(uuid, text, text, bigint, text, integer) from po_worker;
revoke all on function private.confirm_upload(uuid, uuid) from po_worker;
revoke all on function private.user_org_ids(text[]) from po_worker;
revoke all on function private.is_org_member(uuid) from po_worker;
revoke all on function private.has_org_role(uuid, text[]) from po_worker;
revoke all on function public.create_organization(text, text) from po_worker;
revoke all on function public.admin_add_member(text, text, text, text, text) from po_worker;
revoke all on function private.documents_status_guard() from po_worker;
revoke all on function private.jobs_status_guard() from po_worker;
revoke all on function private.extractions_status_guard() from po_worker;
revoke all on function private.documents_insert_guard() from po_worker;
revoke all on function private.jobs_insert_guard() from po_worker;
revoke all on function private.extractions_insert_guard() from po_worker;
revoke all on function private.llm_calls_insert_guard() from po_worker;
revoke all on function private.ensure_org_keeps_an_owner() from po_worker;
revoke all on function private.block_truncate() from po_worker;
revoke all on function private.block_audit_change() from po_worker;

-- ---------------------------------------------------------------------------
-- Q-PR11-4: a queued job always has an attempt left. Without it, a job requeued at its
-- last attempt would be neither claimed nor swept by claim_job, and its document would
-- stay received forever. The table is empty everywhere when this lands.
-- ---------------------------------------------------------------------------
alter table public.jobs
  add constraint jobs_queued_has_attempt_left check (status <> 'queued' or attempts < max_attempts);
