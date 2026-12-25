-- M1 PR 10 (ADR 0014): documents, jobs, extractions, llm_calls; their grants, RLS,
-- policies, and the status and insert guards (OD22).
--
-- Every table: org_id -> organizations on delete cascade; unique (org_id, id) so a child
-- references its parent with the org in the key (sec M2); child FKs are NO ACTION
-- (Q-PR10-12): a parent with children can't be deleted alone, deleting the org removes all.
-- No client role writes any of them; service_role gets nothing (Q-PR10-11).

-- ---------------------------------------------------------------------------
-- documents
-- ---------------------------------------------------------------------------
create table public.documents (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references public.organizations (id) on delete cascade,
  source text not null default 'upload',
  -- Built by register_document as <org_id>/<id>/original (ADR 0013).
  storage_path text not null,
  mime text not null,
  sha256 text not null,
  -- Declared by the API; confirm_upload compares it with the stored object.
  size_bytes bigint not null,
  -- Display only, never logged (ADR 0014 "Logging").
  original_filename text not null,
  -- M6 (email intake); null for uploads.
  sender_email text,
  page_count integer,
  uploaded_by uuid references auth.users (id) on delete set null,
  status text not null default 'awaiting_upload',
  error_code text,
  -- Registration time (Q-PR10-13).
  received_at timestamptz not null default now(),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint documents_org_id_id_key unique (org_id, id),
  constraint documents_org_id_sha256_key unique (org_id, sha256),
  constraint documents_source_valid check (source in ('upload', 'email')),
  constraint documents_status_valid check (
    status in ('awaiting_upload', 'received', 'extracting', 'extracted', 'failed')
  ),
  constraint documents_failed_has_code check (
    (status = 'failed') = (error_code is not null)
    or (status = 'extracting' and error_code = 'spend_limit_reached')
  ),
  constraint documents_error_code_format check (error_code ~ '^[a-z_]{1,64}$'),
  constraint documents_sha256_format check (sha256 ~ '^[0-9a-f]{64}$'),
  constraint documents_mime_valid check (
    mime in (
      'application/pdf', 'image/png', 'image/jpeg', 'message/rfc822',
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'text/csv'
    )
  ),
  constraint documents_size_bytes_range check (size_bytes between 1 and 20971520),
  constraint documents_original_filename_valid check (
    char_length(original_filename) between 1 and 255
    and original_filename !~ '[[:cntrl:]]'
  ),
  constraint documents_page_count_positive check (page_count is null or page_count >= 1)
);

comment on table public.documents is
  'An uploaded purchase order file (ADR 0014). Rows are written only by the definer functions and the worker.';

-- The daily cap counts an org's documents since UTC midnight (register_document).
create index documents_org_id_created_at_idx on public.documents (org_id, created_at);
create index documents_uploaded_by_idx on public.documents (uploaded_by);

-- ---------------------------------------------------------------------------
-- jobs (no payload: sec L8)
-- ---------------------------------------------------------------------------
create table public.jobs (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references public.organizations (id) on delete cascade,
  document_id uuid not null,
  type text not null default 'extract_document',
  status text not null default 'queued',
  attempts integer not null default 0,
  max_attempts integer not null default 3,
  run_after timestamptz not null default now(),
  locked_at timestamptz,
  locked_by text,
  -- The fencing token, a new gen_random_uuid() per claim (ADR 0013).
  lock_token uuid,
  last_error text,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  constraint jobs_org_id_id_key unique (org_id, id),
  constraint jobs_document_fkey foreign key (org_id, document_id)
    references public.documents (org_id, id),
  constraint jobs_type_valid check (type = 'extract_document'),
  constraint jobs_status_valid check (status in ('queued', 'running', 'succeeded', 'failed')),
  constraint jobs_max_attempts_range check (max_attempts between 1 and 10),
  constraint jobs_attempts_range check (attempts between 0 and max_attempts),
  constraint jobs_locked_by_format check (locked_by ~ '^[a-z0-9-]{1,64}$'),
  constraint jobs_last_error_format check (last_error ~ '^[a-z_]{1,64}$')
);

comment on table public.jobs is
  'Work queue (ADR 0013). Not granted to any client role; members see the document status.';

-- At most one live job per document.
create unique index jobs_one_live_per_document on public.jobs (document_id)
  where status in ('queued', 'running');
create index jobs_org_id_document_id_idx on public.jobs (org_id, document_id);

-- ---------------------------------------------------------------------------
-- extractions: one row per run that reached the model
-- ---------------------------------------------------------------------------
create table public.extractions (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references public.organizations (id) on delete cascade,
  document_id uuid not null,
  job_id uuid not null,
  status text not null default 'running',
  error_code text,
  -- <org_id>/<document_id>/parse.v1.json, written before the row (OD13); fixed at insert.
  parse_path text not null,
  model text,
  schema_version text,
  prompt_version text,
  prompt_sha256 text,
  -- text, not jsonb: an invalid or truncated answer is exactly what must be kept (OD12).
  raw_output text,
  parsed jsonb,
  validation_errors jsonb,
  warnings jsonb,
  sources jsonb,
  grounding_checked boolean,
  -- Sums over the run's llm_calls; cost_usd is null if any call's cost is null.
  latency_ms integer,
  input_tokens integer,
  output_tokens integer,
  cost_usd numeric,
  created_at timestamptz not null default now(),
  finished_at timestamptz,
  updated_at timestamptz not null default now(),
  constraint extractions_org_id_id_key unique (org_id, id),
  constraint extractions_document_fkey foreign key (org_id, document_id)
    references public.documents (org_id, id),
  constraint extractions_job_fkey foreign key (org_id, job_id)
    references public.jobs (org_id, id),
  constraint extractions_status_valid check (status in ('running', 'succeeded', 'failed')),
  constraint extractions_failed_has_code check ((status = 'failed') = (error_code is not null)),
  constraint extractions_error_code_format check (error_code ~ '^[a-z_]{1,64}$'),
  constraint extractions_prompt_sha256_format check (prompt_sha256 ~ '^[0-9a-f]{64}$'),
  constraint extractions_latency_ms_non_negative check (latency_ms >= 0),
  constraint extractions_input_tokens_non_negative check (input_tokens >= 0),
  constraint extractions_output_tokens_non_negative check (output_tokens >= 0),
  constraint extractions_cost_usd_non_negative check (cost_usd >= 0)
);

comment on table public.extractions is
  'One extraction run per row (ADR 0014). Members read it without raw_output, cost or tokens (OD23).';

-- One success and one live run per document at most (qa blocker 3).
create unique index extractions_one_succeeded_per_document on public.extractions (document_id)
  where status = 'succeeded';
create unique index extractions_one_running_per_document on public.extractions (document_id)
  where status = 'running';
create index extractions_org_id_document_id_idx on public.extractions (org_id, document_id);
create index extractions_org_id_job_id_idx on public.extractions (org_id, job_id);

-- ---------------------------------------------------------------------------
-- llm_calls: one row per provider call, the schema retry and the mapping call included
-- ---------------------------------------------------------------------------
create table public.llm_calls (
  id uuid primary key default gen_random_uuid(),
  org_id uuid not null references public.organizations (id) on delete cascade,
  extraction_id uuid not null,
  purpose text not null,
  attempt integer not null,
  provider text not null,
  model text not null,
  prompt_version text not null,
  prompt_sha256 text,
  outcome text not null,
  error_code text,
  stop_reason text,
  latency_ms integer,
  -- Null when the provider gave no usage (a transport error).
  input_tokens integer,
  output_tokens integer,
  retries_taken integer not null default 0,
  -- Null for an unpriced model; reserve_usd is what the spend cap charged before the call.
  cost_usd numeric,
  reserve_usd numeric not null,
  -- Written by a run that had lost its fence (ADR 0013).
  fenced boolean not null default false,
  provider_request_id text,
  raw_output text,
  validation_error_count integer not null default 0,
  created_at timestamptz not null default now(),
  constraint llm_calls_org_id_id_key unique (org_id, id),
  constraint llm_calls_extraction_fkey foreign key (org_id, extraction_id)
    references public.extractions (org_id, id),
  constraint llm_calls_purpose_valid check (purpose in ('extract', 'map_columns')),
  constraint llm_calls_attempt_valid check (attempt in (1, 2)),
  constraint llm_calls_outcome_valid check (
    outcome in ('ok', 'invalid_output', 'refusal', 'truncated', 'transport_error')
  ),
  constraint llm_calls_transport_error_has_code check (
    (outcome = 'transport_error') = (error_code is not null)
  ),
  constraint llm_calls_error_code_format check (error_code ~ '^[a-z_]{1,64}$'),
  constraint llm_calls_prompt_sha256_format check (prompt_sha256 ~ '^[0-9a-f]{64}$'),
  constraint llm_calls_latency_ms_non_negative check (latency_ms >= 0),
  constraint llm_calls_input_tokens_non_negative check (input_tokens >= 0),
  constraint llm_calls_output_tokens_non_negative check (output_tokens >= 0),
  constraint llm_calls_retries_taken_non_negative check (retries_taken >= 0),
  constraint llm_calls_cost_usd_non_negative check (cost_usd >= 0),
  constraint llm_calls_reserve_usd_non_negative check (reserve_usd >= 0),
  constraint llm_calls_validation_error_count_non_negative check (validation_error_count >= 0)
);

comment on table public.llm_calls is
  'One row per billed provider call (ADR 0014). Read by org admins and owners only (Q18, OD23).';

-- The spend cap sums an org's calls since UTC midnight (M1-COST).
create index llm_calls_org_id_created_at_idx on public.llm_calls (org_id, created_at);
create index llm_calls_org_id_extraction_id_idx on public.llm_calls (org_id, extraction_id);

-- ---------------------------------------------------------------------------
-- Grants (ADR 0004 explicit grants; OD23). Revoke first: the local CLI's defaults would
-- otherwise differ from hosted. No INSERT/UPDATE/DELETE for any client role.
-- ---------------------------------------------------------------------------
revoke all on table public.documents from public, anon, authenticated, service_role, po_api;
revoke all on table public.jobs from public, anon, authenticated, service_role, po_api;
revoke all on table public.extractions from public, anon, authenticated, service_role, po_api;
revoke all on table public.llm_calls from public, anon, authenticated, service_role, po_api;

grant select on table public.documents to authenticated;
-- Every column except raw_output, cost_usd, input_tokens, output_tokens (OD23): those are
-- readable by admins and owners through llm_calls.
grant select (
  id, org_id, document_id, job_id, status, error_code, parse_path, model, schema_version,
  prompt_version, prompt_sha256, parsed, validation_errors, warnings, sources,
  grounding_checked, latency_ms, created_at, finished_at, updated_at
) on table public.extractions to authenticated;
grant select on table public.llm_calls to authenticated;
-- jobs: no grant to any client role.

-- ---------------------------------------------------------------------------
-- Row level security
-- ---------------------------------------------------------------------------
alter table public.documents enable row level security;
alter table public.documents force row level security;
alter table public.jobs enable row level security;
alter table public.jobs force row level security;
alter table public.extractions enable row level security;
alter table public.extractions force row level security;
alter table public.llm_calls enable row level security;
alter table public.llm_calls force row level security;

-- Members read their orgs' documents; a pending upload only by its uploader (sec N1).
create policy documents_select_member
  on public.documents
  for select
  to authenticated
  using (
    org_id in (select private.user_org_ids())
    and (status <> 'awaiting_upload' or uploaded_by = (select auth.uid()))
  );

create policy extractions_select_member
  on public.extractions
  for select
  to authenticated
  using (org_id in (select private.user_org_ids()));

-- Costs, tokens and raw output: admins and owners only (Q18, OD23).
create policy llm_calls_select_admin
  on public.llm_calls
  for select
  to authenticated
  using (org_id in (select private.user_org_ids(array['owner', 'admin'])));

-- ---------------------------------------------------------------------------
-- Status guards (OD22, ADR 0014 "Status lifecycle"). BEFORE UPDATE OF the status and its
-- code column (Q-PR10-9), SECURITY INVOKER, so current_user is `postgres` inside the
-- definer functions and the operator's session, and `po_worker` in the worker's own
-- statements. Roles are compared as text: before PR 11 creates po_worker no session can
-- match it (fail closed). `postgres` may make every listed pair; po_worker only the worker
-- pairs and never with lease_expired or upload_mismatch; any other role nothing.
-- ---------------------------------------------------------------------------
create function private.documents_status_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if new.status is not distinct from old.status
     and new.error_code is not distinct from old.error_code then
    return new;
  end if;

  if current_user = 'postgres' then
    if new.status is distinct from old.status
       and (old.status, new.status) not in (
         ('awaiting_upload', 'received'),
         ('awaiting_upload', 'failed'),
         ('received', 'extracting'),
         ('extracting', 'extracted'),
         ('extracting', 'failed'),
         ('received', 'failed'),
         ('failed', 'received')
       ) then
      raise exception 'status transition not allowed' using errcode = '23514';
    end if;
    return new;
  end if;

  if current_user = 'po_worker' then
    if new.error_code in ('lease_expired', 'upload_mismatch') then
      raise exception 'status change not allowed for this role' using errcode = '42501';
    end if;
    if new.status is distinct from old.status
       and (old.status, new.status) not in (
         ('received', 'extracting'),
         ('extracting', 'extracted'),
         ('extracting', 'failed'),
         ('received', 'failed')
       ) then
      raise exception 'status transition not allowed' using errcode = '23514';
    end if;
    return new;
  end if;

  raise exception 'status change not allowed for this role' using errcode = '42501';
end;
$$;

create function private.jobs_status_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  -- running -> running (claim_job reclaiming an expired lease) changes no status.
  if new.status is not distinct from old.status
     and new.last_error is not distinct from old.last_error then
    return new;
  end if;

  if current_user = 'postgres' then
    if new.status is distinct from old.status
       and (old.status, new.status) not in (
         ('queued', 'running'),
         ('running', 'queued'),
         ('running', 'succeeded'),
         ('running', 'failed')
       ) then
      raise exception 'status transition not allowed' using errcode = '23514';
    end if;
    return new;
  end if;

  if current_user = 'po_worker' then
    if new.last_error in ('lease_expired', 'upload_mismatch') then
      raise exception 'status change not allowed for this role' using errcode = '42501';
    end if;
    if new.status is distinct from old.status
       and (old.status, new.status) not in (
         ('running', 'queued'),
         ('running', 'succeeded'),
         ('running', 'failed')
       ) then
      raise exception 'status transition not allowed' using errcode = '23514';
    end if;
    return new;
  end if;

  raise exception 'status change not allowed for this role' using errcode = '42501';
end;
$$;

create function private.extractions_status_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if new.status is not distinct from old.status
     and new.error_code is not distinct from old.error_code then
    return new;
  end if;

  if current_user = 'postgres' then
    if new.status is distinct from old.status
       and (old.status, new.status) not in (
         ('running', 'succeeded'),
         ('running', 'failed')
       ) then
      raise exception 'status transition not allowed' using errcode = '23514';
    end if;
    return new;
  end if;

  if current_user = 'po_worker' then
    if new.error_code in ('lease_expired', 'upload_mismatch') then
      raise exception 'status change not allowed for this role' using errcode = '42501';
    end if;
    if new.status is distinct from old.status
       and (old.status, new.status) not in (
         ('running', 'succeeded'),
         ('running', 'failed')
       ) then
      raise exception 'status transition not allowed' using errcode = '23514';
    end if;
    return new;
  end if;

  raise exception 'status change not allowed for this role' using errcode = '42501';
end;
$$;

-- ---------------------------------------------------------------------------
-- Insert guards: the initial state and the role that may create each row.
-- documents and jobs: the definer functions (postgres); extractions and llm_calls: the
-- worker (po_worker, ADR 0013).
-- ---------------------------------------------------------------------------
create function private.documents_insert_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if current_user <> 'postgres' then
    raise exception 'insert not allowed for this role' using errcode = '42501';
  end if;
  if new.status is distinct from 'awaiting_upload' then
    raise exception 'invalid initial state' using errcode = '23514';
  end if;
  return new;
end;
$$;

create function private.jobs_insert_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if current_user <> 'postgres' then
    raise exception 'insert not allowed for this role' using errcode = '42501';
  end if;
  if new.status is distinct from 'queued'
     or new.attempts is distinct from 0
     or new.locked_at is not null
     or new.locked_by is not null
     or new.lock_token is not null then
    raise exception 'invalid initial state' using errcode = '23514';
  end if;
  return new;
end;
$$;

create function private.extractions_insert_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if current_user <> 'po_worker' then
    raise exception 'insert not allowed for this role' using errcode = '42501';
  end if;
  if new.status is distinct from 'running' then
    raise exception 'invalid initial state' using errcode = '23514';
  end if;
  return new;
end;
$$;

create function private.llm_calls_insert_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if current_user <> 'po_worker' then
    raise exception 'insert not allowed for this role' using errcode = '42501';
  end if;
  return new;
end;
$$;

-- Trigger functions are never called directly; EXECUTE isn't checked when a trigger fires.
revoke all on function private.documents_status_guard() from public, anon, authenticated, service_role, po_api;
revoke all on function private.jobs_status_guard() from public, anon, authenticated, service_role, po_api;
revoke all on function private.extractions_status_guard() from public, anon, authenticated, service_role, po_api;
revoke all on function private.documents_insert_guard() from public, anon, authenticated, service_role, po_api;
revoke all on function private.jobs_insert_guard() from public, anon, authenticated, service_role, po_api;
revoke all on function private.extractions_insert_guard() from public, anon, authenticated, service_role, po_api;
revoke all on function private.llm_calls_insert_guard() from public, anon, authenticated, service_role, po_api;

create trigger documents_status_guard
  before update of status, error_code on public.documents
  for each row execute function private.documents_status_guard();
create trigger jobs_status_guard
  before update of status, last_error on public.jobs
  for each row execute function private.jobs_status_guard();
create trigger extractions_status_guard
  before update of status, error_code on public.extractions
  for each row execute function private.extractions_status_guard();

create trigger documents_insert_guard
  before insert on public.documents
  for each row execute function private.documents_insert_guard();
create trigger jobs_insert_guard
  before insert on public.jobs
  for each row execute function private.jobs_insert_guard();
create trigger extractions_insert_guard
  before insert on public.extractions
  for each row execute function private.extractions_insert_guard();
create trigger llm_calls_insert_guard
  before insert on public.llm_calls
  for each row execute function private.llm_calls_insert_guard();
