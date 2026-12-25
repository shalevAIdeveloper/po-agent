-- M1 PR 10: public.extractions and public.llm_calls (ADR 0014): columns, checks, composite
-- FKs, partial unique indexes, column grants (OD23), who reads llm_calls (Q18), the insert
-- and status guards.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(71);

-- The worker cases run as the real po_worker (M1 PR 11, plan D3): its real grants and
-- org-scoped policies, with po.worker_org_id set per org as the worker sets it. postgres
-- has ADMIN on po_worker (probe W1); this membership rolls back with the test.
grant po_worker to postgres with inherit false, set true;
-- pgTAP lives in `extensions`; the test calls its functions as po_worker.
grant usage on schema extensions to po_worker;

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000000801', 'owner801@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000802', 'admin802@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000803', 'reviewer803@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000804', 'admin804@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000008a0', 'Extractions A', 'pgtap-extractions-a'),
  ('feed0000-0000-4000-8000-0000000008b0', 'Extractions B', 'pgtap-extractions-b');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-000000000801', 'owner'),
  ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-000000000802', 'admin'),
  ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-000000000803', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000008b0', 'feed0000-0000-4000-8000-000000000804', 'admin');

-- Documents 1-6 in A, 7 in B, each received with a running job (as register_document,
-- confirm_upload and claim_job would leave them).
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
select ('feed0000-0000-4000-8000-00000d08000' || n)::uuid, o.org,
       o.org::text || '/feed0000-0000-4000-8000-00000d08000' || n || '/original',
       'application/pdf', lpad(n::text, 64, '0'), 100, 'po.pdf', 'feed0000-0000-4000-8000-000000000801'
from generate_series(1, 7) as n
cross join lateral (select case when n = 7 then 'feed0000-0000-4000-8000-0000000008b0'::uuid
                                else 'feed0000-0000-4000-8000-0000000008a0'::uuid end as org) as o;
update public.documents set status = 'received' where id::text like 'feed0000-0000-4000-8000-00000d08000_';
insert into public.jobs (id, org_id, document_id)
select ('feed0000-0000-4000-8000-00000b08000' || substr(d.id::text, 36, 1))::uuid, d.org_id, d.id
from public.documents d where d.id::text like 'feed0000-0000-4000-8000-00000d08000_';
update public.jobs set status = 'running' where id::text like 'feed0000-0000-4000-8000-00000b08000_';

-- A run's extraction row, as the worker inserts it: without id, which po_worker can't
-- insert (ADR 0013). The fixtures still name their rows: inside this transaction only, the
-- id default takes pgtap.extraction_id when the helper sets it (grants and policies untouched).
alter table public.extractions
  alter column id set default coalesce(nullif(current_setting('pgtap.extraction_id', true), '')::uuid, gen_random_uuid());
create function pg_temp.pgtap_extraction(p_id uuid, p_org uuid, p_doc uuid, p_job uuid)
returns void
language sql
as $$
  select set_config('pgtap.extraction_id', p_id::text, true);
  insert into public.extractions (org_id, document_id, job_id, parse_path)
  values (p_org, p_doc, p_job, p_org::text || '/' || p_doc::text || '/parse.v1.json');
  select set_config('pgtap.extraction_id', '', true);
$$;

-- The worker's cases are in org A unless switched to B below.
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000008a0', true);

-- ===== columns =====
select results_eq(
  $$ select column_name::text collate "default", data_type::text collate "default", is_nullable::text collate "default"
     from information_schema.columns
     where table_schema = 'public' and table_name = 'extractions'
     order by ordinal_position $$,
  $$ values
     ('id', 'uuid', 'NO'), ('org_id', 'uuid', 'NO'), ('document_id', 'uuid', 'NO'),
     ('job_id', 'uuid', 'NO'), ('status', 'text', 'NO'), ('error_code', 'text', 'YES'),
     ('parse_path', 'text', 'NO'), ('model', 'text', 'YES'), ('schema_version', 'text', 'YES'),
     ('prompt_version', 'text', 'YES'), ('prompt_sha256', 'text', 'YES'),
     ('raw_output', 'text', 'YES'), ('parsed', 'jsonb', 'YES'),
     ('validation_errors', 'jsonb', 'YES'), ('warnings', 'jsonb', 'YES'),
     ('sources', 'jsonb', 'YES'), ('grounding_checked', 'boolean', 'YES'),
     ('latency_ms', 'integer', 'YES'), ('input_tokens', 'integer', 'YES'),
     ('output_tokens', 'integer', 'YES'), ('cost_usd', 'numeric', 'YES'),
     ('created_at', 'timestamp with time zone', 'NO'),
     ('finished_at', 'timestamp with time zone', 'YES'),
     ('updated_at', 'timestamp with time zone', 'NO') $$,
  'extractions has exactly ADR 0014''s columns; raw_output is text (OD12)'
);
select results_eq(
  $$ select column_name::text collate "default", data_type::text collate "default", is_nullable::text collate "default", column_default::text collate "default"
     from information_schema.columns
     where table_schema = 'public' and table_name = 'llm_calls'
     order by ordinal_position $$,
  $$ values
     ('id', 'uuid', 'NO', 'gen_random_uuid()'), ('org_id', 'uuid', 'NO', null),
     ('extraction_id', 'uuid', 'NO', null), ('purpose', 'text', 'NO', null),
     ('attempt', 'integer', 'NO', null), ('provider', 'text', 'NO', null),
     ('model', 'text', 'NO', null), ('prompt_version', 'text', 'NO', null),
     ('prompt_sha256', 'text', 'YES', null), ('outcome', 'text', 'NO', null),
     ('error_code', 'text', 'YES', null), ('stop_reason', 'text', 'YES', null),
     ('latency_ms', 'integer', 'YES', null), ('input_tokens', 'integer', 'YES', null),
     ('output_tokens', 'integer', 'YES', null), ('retries_taken', 'integer', 'NO', '0'),
     ('cost_usd', 'numeric', 'YES', null), ('reserve_usd', 'numeric', 'NO', null),
     ('fenced', 'boolean', 'NO', 'false'), ('provider_request_id', 'text', 'YES', null),
     ('raw_output', 'text', 'YES', null), ('validation_error_count', 'integer', 'NO', '0'),
     ('created_at', 'timestamp with time zone', 'NO', 'now()') $$,
  'llm_calls has exactly ADR 0014''s columns: raw_output text, reserve_usd not null, fenced default false'
);

-- ===== insert guard =====
select throws_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080099', 'feed0000-0000-4000-8000-0000000008a0',
       'feed0000-0000-4000-8000-00000d080001', 'feed0000-0000-4000-8000-00000b080001') $$,
  '42501', 'insert not allowed for this role', 'postgres cannot insert an extraction (worker only)'
);

set local role po_worker;
select lives_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080001', 'feed0000-0000-4000-8000-0000000008a0',
       'feed0000-0000-4000-8000-00000d080001', 'feed0000-0000-4000-8000-00000b080001') $$,
  'po_worker inserts an extraction (running)'
);
select throws_ok(
  $$ insert into public.extractions (org_id, document_id, job_id, parse_path, status)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000d080002',
             'feed0000-0000-4000-8000-00000b080002', 'x', 'succeeded') $$,
  '23514', 'invalid initial state', 'an extraction must start running'
);
select lives_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080002', 'feed0000-0000-4000-8000-0000000008a0',
       'feed0000-0000-4000-8000-00000d080002', 'feed0000-0000-4000-8000-00000b080002') $$,
  'po_worker inserts a second document''s extraction'
);

-- partial unique indexes (qa blocker 3)
select throws_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080011', 'feed0000-0000-4000-8000-0000000008a0',
       'feed0000-0000-4000-8000-00000d080001', 'feed0000-0000-4000-8000-00000b080001') $$,
  '23505', null, 'a second running extraction for the same document is refused'
);

-- composite FKs (sec M2)
select throws_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080012', 'feed0000-0000-4000-8000-0000000008a0',
       'feed0000-0000-4000-8000-00000d080007', 'feed0000-0000-4000-8000-00000b080003') $$,
  '23503', null, 'an extraction in org A with org B''s document is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080013', 'feed0000-0000-4000-8000-0000000008a0',
       'feed0000-0000-4000-8000-00000d080003', 'feed0000-0000-4000-8000-00000b080007') $$,
  '23503', null, 'an extraction in org A with org B''s job is refused'
);
-- After the FK checks: org B's document must have no running extraction for them.
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000008b0', true);
select lives_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080007', 'feed0000-0000-4000-8000-0000000008b0',
       'feed0000-0000-4000-8000-00000d080007', 'feed0000-0000-4000-8000-00000b080007') $$,
  'po_worker inserts org B''s extraction'
);
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000008a0', true);

-- ===== llm_calls inserts and checks (as the worker) =====
select lives_ok(
  $$ insert into public.llm_calls
       (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, prompt_sha256,
        outcome, latency_ms, input_tokens, output_tokens, cost_usd, reserve_usd, raw_output)
     values
       ('feed0000-0000-4000-8000-0000000008a0',
        'feed0000-0000-4000-8000-00000e080001', 'extract', 1, 'anthropic', 'model-x', 'extract_po/v2',
        repeat('a', 64), 'ok', 1200, 1000, 200, 0.012, 0.05, '{"not": "json"') $$,
  'po_worker inserts an llm_call (raw_output may be invalid JSON)'
);
select lives_ok(
  $$ insert into public.llm_calls
       (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, error_code, reserve_usd)
     values
       ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 2,
        'anthropic', 'model-x', 'extract_po/v2', 'transport_error', 'llm_timeout', 0.05) $$,
  'a transport_error row with its code and no usage'
);
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000008b0', true);
select lives_ok(
  $$ insert into public.llm_calls
       (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values
       ('feed0000-0000-4000-8000-0000000008b0', 'feed0000-0000-4000-8000-00000e080007', 'map_columns', 1,
        'anthropic', 'model-x', 'map_columns/v1', 'ok', 0.01) $$,
  'org B''s llm_call'
);
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000008a0', true);
select is(
  (select fenced from public.llm_calls where latency_ms = 1200 and raw_output = '{"not": "json"'),
  false,
  'fenced defaults to false'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080007', 'extract', 1,
             'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01) $$,
  '23503', null, 'an llm_call in org A with org B''s extraction is refused'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 1,
             'anthropic', 'model-x', 'extract_po/v2', 'ok') $$,
  '23502', null, 'reserve_usd is required'
);

create function pg_temp.pgtap_call_with(p_column text, p_value text)
returns void
language plpgsql
as $$
begin
  execute format(
    'insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, '
    'prompt_version, outcome, reserve_usd, %1$I) values ('
    '''feed0000-0000-4000-8000-0000000008a0'', ''feed0000-0000-4000-8000-00000e080001'', '
    '''extract'', 1, ''anthropic'', ''model-x'', ''extract_po/v2'', ''ok'', 0.01, %2$L)',
    p_column, p_value);
end;
$$;
-- Columns that pgtap_call_with already sets (purpose, attempt, outcome, reserve_usd) get a
-- statement of their own.
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'summarize', 1,
             'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01) $$,
  '23514', null, 'purpose is extract or map_columns'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 3,
             'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01) $$,
  '23514', null, 'attempt is 1 or 2'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 1,
             'anthropic', 'model-x', 'extract_po/v2', 'transport_error', 0.01) $$,
  '23514', null, 'a transport_error needs an error_code'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 1,
             'anthropic', 'model-x', 'extract_po/v2', 'cancelled', 0.01) $$,
  '23514', null, 'outcome is one of the five'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 1,
             'anthropic', 'model-x', 'extract_po/v2', 'ok', -0.01) $$,
  '23514', null, 'reserve_usd is not negative'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('error_code', 'llm_timeout') $$,
  '23514', null, 'an ok call has no error_code'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('cost_usd', '-0.001') $$,
  '23514', null, 'llm_calls.cost_usd is not negative'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('latency_ms', '-1') $$,
  '23514', null, 'llm_calls.latency_ms is not negative'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('input_tokens', '-1') $$,
  '23514', null, 'llm_calls.input_tokens is not negative'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('output_tokens', '-1') $$,
  '23514', null, 'llm_calls.output_tokens is not negative'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('retries_taken', '-1') $$,
  '23514', null, 'llm_calls.retries_taken is not negative'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('validation_error_count', '-1') $$,
  '23514', null, 'llm_calls.validation_error_count is not negative'
);
select throws_ok(
  $$ select pg_temp.pgtap_call_with('prompt_sha256', repeat('A', 64)) $$,
  '23514', null, 'llm_calls.prompt_sha256 is 64 lower-case hex'
);
reset role;

-- ===== extraction checks (updates as postgres; same-status updates pass the guard) =====
select throws_ok(
  $$ update public.extractions set error_code = 'llm_timeout' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'a running extraction has no error_code'
);
select throws_ok(
  $$ update public.extractions set prompt_sha256 = 'abc' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'extractions.prompt_sha256 is 64 lower-case hex'
);
select throws_ok(
  $$ update public.extractions set latency_ms = -1 where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'extractions.latency_ms is not negative'
);
select throws_ok(
  $$ update public.extractions set input_tokens = -1 where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'extractions.input_tokens is not negative'
);
select throws_ok(
  $$ update public.extractions set output_tokens = -1 where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'extractions.output_tokens is not negative'
);
select throws_ok(
  $$ update public.extractions set cost_usd = -1 where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'extractions.cost_usd is not negative'
);
select throws_ok(
  $$ update public.extractions set status = 'failed' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'a failed extraction must have an error_code'
);
select throws_ok(
  $$ update public.extractions set status = 'failed', error_code = 'LLM' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '23514', null, 'extractions.error_code must match ^[a-z_]{1,64}$'
);

-- ===== extraction status guard =====
set local role po_worker;
select lives_ok(
  $$ update public.extractions set status = 'succeeded', raw_output = 'x', parsed = '{}', cost_usd = 0.01,
            input_tokens = 10, output_tokens = 5, warnings = '[]', finished_at = now()
     where id = 'feed0000-0000-4000-8000-00000e080001' $$,
  'po_worker: extraction running -> succeeded'
);
select throws_ok(
  $$ update public.extractions set status = 'running' where id = 'feed0000-0000-4000-8000-00000e080001' $$,
  '23514', 'status transition not allowed', 'po_worker: extraction succeeded -> running is refused'
);
select throws_ok(
  $$ update public.extractions set status = 'failed', error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '42501', 'status change not allowed for this role', 'po_worker: extraction -> failed with lease_expired is refused'
);
select lives_ok(
  $$ update public.extractions set status = 'failed', error_code = 'llm_refusal' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  'po_worker: extraction running -> failed'
);
select throws_ok(
  $$ update public.extractions set error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '42501', 'status change not allowed for this role', 'po_worker: lease_expired is refused without a status change (Q-PR10-9)'
);
-- A new run of document 1 (its first extraction succeeded): a second success is refused.
select lives_ok(
  $$ select pg_temp.pgtap_extraction('feed0000-0000-4000-8000-00000e080021', 'feed0000-0000-4000-8000-0000000008a0',
       'feed0000-0000-4000-8000-00000d080001', 'feed0000-0000-4000-8000-00000b080001') $$,
  'a new running extraction once the previous one finished'
);
select throws_ok(
  $$ update public.extractions set status = 'succeeded' where id = 'feed0000-0000-4000-8000-00000e080021' $$,
  '23505', null, 'a second succeeded extraction for the same document is refused'
);
reset role;
select lives_ok(
  $$ update public.extractions set status = 'failed', error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000e080021' $$,
  'postgres: extraction running -> failed with lease_expired (claim_job)'
);
select throws_ok(
  $$ update public.extractions set status = 'running', error_code = null where id = 'feed0000-0000-4000-8000-00000e080021' $$,
  '23514', 'status transition not allowed', 'postgres: extraction failed -> running is refused'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 1,
             'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01) $$,
  '42501', 'insert not allowed for this role', 'postgres cannot insert an llm_call (worker only)'
);

-- ===== child FKs: (org_id, ...) composite, NO ACTION (Q-PR10-12, sec M2) =====
select results_eq(
  $$ select c.conrelid::regclass::text collate "default", c.confrelid::regclass::text collate "default",
            c.confdeltype::text collate "default", array_agg(a.attname::text collate "default" order by k.ord)
     from pg_constraint c
     cross join lateral unnest(c.conkey) with ordinality as k (attnum, ord)
     join pg_attribute a on a.attrelid = c.conrelid and a.attnum = k.attnum
     where c.contype = 'f' and c.conrelid in ('public.extractions'::regclass, 'public.llm_calls'::regclass)
     group by c.oid, c.conrelid, c.confrelid, c.confdeltype
     order by 1, 2 $$,
  $$ values ('extractions', 'documents', 'a', array['org_id', 'document_id']),
            ('extractions', 'jobs', 'a', array['org_id', 'job_id']),
            ('extractions', 'organizations', 'c', array['org_id']),
            ('llm_calls', 'extractions', 'a', array['org_id', 'extraction_id']),
            ('llm_calls', 'organizations', 'c', array['org_id']) $$,
  'extractions and llm_calls reference their parents by (org_id, id), NO ACTION; the org on delete cascade'
);
select throws_ok(
  $$ delete from public.documents where id = 'feed0000-0000-4000-8000-00000d080001' $$,
  '23503', null, 'a document with an extraction can''t be deleted on its own'
);
select throws_ok(
  $$ delete from public.jobs where id = 'feed0000-0000-4000-8000-00000b080002' $$,
  '23503', null, 'a job with an extraction can''t be deleted on its own'
);
select throws_ok(
  $$ delete from public.extractions where id = 'feed0000-0000-4000-8000-00000e080001' $$,
  '23503', null, 'an extraction with llm_calls can''t be deleted on its own (billing rows stay)'
);

-- ===== grants (OD23) =====
select results_eq(
  $$ select a.attname::text collate "default"
     from pg_attribute a
     where a.attrelid = 'public.extractions'::regclass and a.attnum > 0 and not a.attisdropped
       and has_column_privilege('authenticated', a.attrelid, a.attnum, 'SELECT')
     order by a.attnum $$,
  $$ values ('id'), ('org_id'), ('document_id'), ('job_id'), ('status'), ('error_code'), ('parse_path'),
            ('model'), ('schema_version'), ('prompt_version'), ('prompt_sha256'), ('parsed'),
            ('validation_errors'), ('warnings'), ('sources'), ('grounding_checked'), ('latency_ms'),
            ('created_at'), ('finished_at'), ('updated_at') $$,
  'extractions: members read every column except raw_output, cost_usd, input_tokens, output_tokens'
);
select ok(
  has_table_privilege('authenticated', 'public.llm_calls', 'SELECT'),
  'llm_calls: SELECT for authenticated (the policy limits it to admins and owners)'
);
select is_empty(
  $$ select t.relname || ' -> ' || r.rolname
     from (values ('extractions'), ('llm_calls')) as t (relname)
     cross join (values ('anon'), ('authenticated'), ('service_role'), ('po_api')) as r (rolname)
     where has_table_privilege(r.rolname, ('public.' || t.relname)::regclass, 'INSERT, UPDATE, DELETE, TRUNCATE')
        or has_any_column_privilege(r.rolname, ('public.' || t.relname)::regclass, 'INSERT, UPDATE')
        or (r.rolname <> 'authenticated'
            and has_any_column_privilege(r.rolname, ('public.' || t.relname)::regclass, 'SELECT')) $$,
  'extractions, llm_calls: no client writes; no read for anon, service_role or po_api'
);
select results_eq(
  $$ select tablename::text collate "default", policyname::text collate "default", cmd::text collate "default", roles::text collate "default", qual is not null, with_check is null
     from pg_policies
     where schemaname = 'public' and tablename in ('extractions', 'llm_calls')
       and roles <> array['po_worker']::name[]
     order by 1 $$,
  $$ values ('extractions', 'extractions_select_member', 'SELECT', '{authenticated}', true, true),
            ('llm_calls', 'llm_calls_select_admin', 'SELECT', '{authenticated}', true, true) $$,
  'one SELECT policy each, for authenticated (po_worker''s: pgTAP 15)'
);

-- ===== reads as members =====
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000803","role":"authenticated"}', true);
select results_eq(
  $$ select id, status, parsed, warnings from public.extractions
     where id = 'feed0000-0000-4000-8000-00000e080001' $$,
  $$ values ('feed0000-0000-4000-8000-00000e080001'::uuid, 'succeeded'::text, '{}'::jsonb, '[]'::jsonb) $$,
  'a reviewer reads parsed, status and warnings of their org''s extraction'
);
select throws_ok($$ select raw_output from public.extractions $$, '42501', null, 'a reviewer cannot read extractions.raw_output');
select throws_ok($$ select cost_usd from public.extractions $$, '42501', null, 'a reviewer cannot read extractions.cost_usd');
select throws_ok($$ select input_tokens from public.extractions $$, '42501', null, 'a reviewer cannot read extractions.input_tokens');
select throws_ok($$ select output_tokens from public.extractions $$, '42501', null, 'a reviewer cannot read extractions.output_tokens');
select results_eq(
  $$ select id from public.extractions order by id $$,
  $$ values ('feed0000-0000-4000-8000-00000e080001'::uuid), ('feed0000-0000-4000-8000-00000e080002'::uuid),
            ('feed0000-0000-4000-8000-00000e080021'::uuid) $$,
  'a reviewer sees only their org''s extractions'
);
select is_empty($$ select 1 from public.llm_calls $$, 'a reviewer reads no llm_calls (Q18)');
select throws_ok(
  $$ update public.extractions set status = 'failed', error_code = 'x' $$,
  '42501', null, 'extractions: no client UPDATE'
);
select throws_ok(
  $$ delete from public.extractions $$,
  '42501', null, 'extractions: no client DELETE'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     values ('feed0000-0000-4000-8000-0000000008a0', 'feed0000-0000-4000-8000-00000e080001', 'extract', 1, 'a', 'm', 'p', 'ok', 0) $$,
  '42501', null, 'llm_calls: no client INSERT'
);
select throws_ok(
  $$ delete from public.llm_calls $$,
  '42501', null, 'llm_calls: no client DELETE'
);

select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000802","role":"authenticated"}', true);
select results_eq(
  $$ select count(*), sum(cost_usd), max(raw_output) from public.llm_calls $$,
  $$ values (2::bigint, 0.012::numeric, '{"not": "json"'::text) $$,
  'an admin reads their org''s llm_calls, with cost and raw output'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000801","role":"authenticated"}', true);
select is(
  (select count(*) from public.llm_calls),
  2::bigint,
  'an owner reads their org''s llm_calls'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000804","role":"authenticated"}', true);
select results_eq(
  $$ select org_id from public.llm_calls $$,
  $$ values ('feed0000-0000-4000-8000-0000000008b0'::uuid) $$,
  'org B''s admin reads only org B''s llm_calls'
);
select results_eq(
  $$ select id from public.extractions $$,
  $$ values ('feed0000-0000-4000-8000-00000e080007'::uuid) $$,
  'org B''s admin sees only org B''s extraction'
);
reset role;

-- ===== the guard doesn't depend on grants: a client with a temporary UPDATE grant =====
grant update on public.extractions to authenticated;
create policy pgtap_tmp_client on public.extractions for update to authenticated using (true) with check (true);
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000801","role":"authenticated"}', true);
select throws_ok(
  $$ update public.extractions set status = 'succeeded' where id = 'feed0000-0000-4000-8000-00000e080002' $$,
  '42501', 'status change not allowed for this role', 'authenticated with an UPDATE grant still cannot change an extraction status'
);
reset role;

select * from finish();
rollback;
