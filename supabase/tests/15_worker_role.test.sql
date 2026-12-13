-- M1 PR 11: the worker's role po_worker (ADR 0013 "Database role po_worker", "Org scoping
-- per transaction"): attributes, no membership, exactly ADR 0013's column grants, nothing
-- else anywhere, EXECUTE on claim_job only, one org-scoped policy per granted command, the
-- guard on every other policy, org scoping by po.worker_org_id, and the trigger role paths
-- refused to po_worker (OD22; the same pairs through the definers: 11, 12, 16).
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(61);

-- ===== attributes and membership =====
select ok(
  exists (select 1 from pg_roles where rolname = 'po_worker' and rolcanlogin),
  'po_worker exists and can log in'
);
select is_empty(
  $$ select rolname from pg_roles
     where rolname = 'po_worker'
       and (rolsuper or rolbypassrls or rolcreaterole or rolcreatedb or rolreplication or rolinherit) $$,
  'po_worker is NOINHERIT and has no superuser/bypassrls/createrole/createdb/replication'
);
select is_empty(
  $$ select m.roleid::regrole::text from pg_auth_members m where m.member = 'po_worker'::regrole $$,
  'po_worker is a member of no role'
);
select is_empty(
  $$ select r.rolname from (values ('authenticated'), ('anon'), ('service_role'), ('po_api'),
                                   ('postgres'), ('supabase_admin')) as r (rolname)
     where pg_has_role('po_worker', r.rolname, 'MEMBER') $$,
  'po_worker cannot become authenticated, anon, service_role, po_api, postgres or supabase_admin'
);
select results_eq(
  $$ select unnest(s.setconfig) collate "C" as setting
     from pg_db_role_setting s
     join pg_roles r on r.oid = s.setrole
     where r.rolname = 'po_worker' and s.setdatabase = 0
     order by 1 $$,
  $$ values ('idle_in_transaction_session_timeout=15s'::text collate "C"),
            ('statement_timeout=8s'::text collate "C") $$,
  'po_worker has exactly its two timeouts (8 s statement, 15 s idle in transaction)'
);

-- ===== privileges (as postgres) =====
create temporary table pgtap_worker_grants (tbl text, priv text, col text) on commit drop;
insert into pgtap_worker_grants (tbl, priv, col)
select 'jobs', 'SELECT', c from unnest(array[
  'id', 'org_id', 'document_id', 'type', 'status', 'attempts', 'max_attempts', 'run_after',
  'locked_at', 'locked_by', 'lock_token', 'last_error', 'requeues']) as c
union all
select 'jobs', 'UPDATE', c from unnest(array['status', 'attempts', 'requeues', 'run_after', 'last_error', 'updated_at']) as c
union all
select 'documents', 'SELECT', c from unnest(array[
  'id', 'org_id', 'source', 'storage_path', 'mime', 'sha256', 'size_bytes', 'page_count',
  'status', 'error_code']) as c
union all
select 'documents', 'UPDATE', c from unnest(array['status', 'error_code', 'page_count', 'updated_at']) as c
union all
select 'extractions', 'SELECT', c from unnest(array[
  'id', 'org_id', 'document_id', 'job_id', 'status', 'error_code', 'parse_path', 'model',
  'schema_version', 'prompt_version', 'prompt_sha256', 'raw_output', 'parsed',
  'validation_errors', 'warnings', 'sources', 'grounding_checked', 'latency_ms',
  'input_tokens', 'output_tokens', 'cost_usd', 'created_at', 'finished_at', 'updated_at']) as c
union all
select 'extractions', 'INSERT', c from unnest(array['org_id', 'document_id', 'job_id', 'status', 'parse_path']) as c
union all
select 'extractions', 'UPDATE', c from unnest(array[
  'status', 'error_code', 'model', 'schema_version', 'prompt_version', 'prompt_sha256',
  'raw_output', 'parsed', 'validation_errors', 'warnings', 'sources', 'grounding_checked',
  'latency_ms', 'input_tokens', 'output_tokens', 'cost_usd', 'finished_at', 'updated_at']) as c
union all
select 'llm_calls', 'SELECT', c from unnest(array[
  'id', 'org_id', 'extraction_id', 'purpose', 'attempt', 'provider', 'model', 'prompt_version',
  'prompt_sha256', 'outcome', 'error_code', 'stop_reason', 'latency_ms', 'input_tokens',
  'output_tokens', 'retries_taken', 'cost_usd', 'reserve_usd', 'fenced', 'provider_request_id',
  'raw_output', 'validation_error_count', 'created_at']) as c
union all
select 'llm_calls', 'INSERT', c from unnest(array[
  'org_id', 'extraction_id', 'purpose', 'attempt', 'provider', 'model', 'prompt_version',
  'prompt_sha256', 'outcome', 'error_code', 'stop_reason', 'latency_ms', 'input_tokens',
  'output_tokens', 'retries_taken', 'cost_usd', 'reserve_usd', 'fenced', 'provider_request_id',
  'raw_output', 'validation_error_count']) as c;

-- The column ACLs themselves (aclexplode), so a grant through any other path shows too.
select results_eq(
  $$ select c.relname::text collate "C", x.privilege_type::text collate "C",
            array_agg(a.attname::text collate "C" order by a.attname::text collate "C")
     from pg_attribute a
     join pg_class c on c.oid = a.attrelid
     join pg_namespace n on n.oid = c.relnamespace
     cross join lateral aclexplode(a.attacl) x
     where x.grantee = 'po_worker'::regrole
     group by 1, 2
     order by 1, 2 $$,
  $$ select tbl collate "C", priv collate "C", array_agg(col collate "C" order by col collate "C")
     from pgtap_worker_grants
     group by 1, 2
     order by 1, 2 $$,
  'po_worker''s column grants equal ADR 0013''s table exactly (and are all in public)'
);
select is_empty(
  $$ select c.oid::regclass::text from pg_class c cross join lateral aclexplode(c.relacl) x
     where x.grantee = 'po_worker'::regrole $$,
  'po_worker holds no table-level privilege anywhere'
);
select is_empty(
  $$ select n.nspname || '.' || c.relname
     from pg_class c
     join pg_namespace n on n.oid = c.relnamespace
     where n.nspname in ('public', 'private', 'auth', 'storage')
       and not (n.nspname = 'public' and c.relname in ('documents', 'jobs', 'extractions', 'llm_calls'))
       and ((c.relkind in ('r', 'p', 'v', 'm', 'f')
             and (has_table_privilege('po_worker', c.oid, 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
                  or has_any_column_privilege('po_worker', c.oid, 'SELECT, INSERT, UPDATE, REFERENCES')))
            or (c.relkind = 'S' and has_sequence_privilege('po_worker', c.oid, 'USAGE, SELECT, UPDATE'))) $$,
  'nothing else in public, private, auth or storage (organizations, memberships, audit, objects)'
);
select is_empty(
  $$ select n.nspname || '.' || c.relname
     from pg_class c
     join pg_namespace n on n.oid = c.relnamespace
     where c.relkind in ('r', 'p', 'v', 'm', 'f')
       and c.relpersistence <> 't'  -- pgTAP's own session tables are granted to PUBLIC
       and has_table_privilege('po_worker', c.oid, 'DELETE, TRUNCATE') $$,
  'po_worker can DELETE or TRUNCATE nothing, in any schema'
);
select ok(
  has_schema_privilege('po_worker', 'private', 'USAGE')
  and has_schema_privilege('po_worker', 'public', 'USAGE')
  and not has_schema_privilege('po_worker', 'private', 'CREATE')
  and not has_schema_privilege('po_worker', 'public', 'CREATE')
  and not has_schema_privilege('po_worker', 'auth', 'USAGE')
  and not has_schema_privilege('po_worker', 'storage', 'USAGE')
  and not has_schema_privilege('po_worker', 'extensions', 'USAGE'),
  'schemas: USAGE on public and private only, CREATE nowhere'
);
select results_eq(
  $$ select p.oid::regprocedure::text collate "C"
     from pg_proc p
     join pg_namespace n on n.oid = p.pronamespace
     where n.nspname in ('public', 'private')
       and has_function_privilege('po_worker', p.oid, 'EXECUTE')
     order by 1 $$,
  $$ values ('private.claim_job(text,integer)'::text collate "C") $$,
  'po_worker can EXECUTE exactly private.claim_job in public and private'
);

-- ===== policies =====
select results_eq(
  $$ select tablename::text collate "C", policyname::text collate "C", cmd::text collate "C", permissive::text collate "C"
     from pg_policies
     where roles = array['po_worker']::name[]
     order by 1, 2 $$,
  $$ values ('documents'::text collate "C", 'documents_select_worker'::text collate "C", 'SELECT'::text collate "C", 'PERMISSIVE'::text collate "C"),
            ('documents', 'documents_update_worker', 'UPDATE', 'PERMISSIVE'),
            ('extractions', 'extractions_insert_worker', 'INSERT', 'PERMISSIVE'),
            ('extractions', 'extractions_select_worker', 'SELECT', 'PERMISSIVE'),
            ('extractions', 'extractions_update_worker', 'UPDATE', 'PERMISSIVE'),
            ('jobs', 'jobs_select_worker', 'SELECT', 'PERMISSIVE'),
            ('jobs', 'jobs_update_worker', 'UPDATE', 'PERMISSIVE'),
            ('llm_calls', 'llm_calls_insert_worker', 'INSERT', 'PERMISSIVE'),
            ('llm_calls', 'llm_calls_select_worker', 'SELECT', 'PERMISSIVE') $$,
  'one policy to po_worker per granted command on the four tables, and no other'
);
-- Every clause the command has is present and is exactly the org match (fail closed), as
-- PG 17 deparses it. `is not true`, not `not (...)`: a missing clause is null, and `not null`
-- would drop the row and pass.
create temporary table pgtap_org_match (expr text) on commit drop;
insert into pgtap_org_match values
  ($q$(org_id = (NULLIF(( SELECT current_setting('po.worker_org_id'::text, true) AS current_setting), ''::text))::uuid)$q$);
select is_empty(
  $$ select policyname from pg_policies, pgtap_org_match m
     where roles = array['po_worker']::name[]
       and (
         case cmd
           when 'SELECT' then with_check is null and qual = m.expr
           when 'INSERT' then qual is null and with_check = m.expr
           when 'UPDATE' then qual = m.expr and with_check = m.expr
           else false
         end
       ) is not true $$,
  'every po_worker policy states org_id = nullif((select current_setting(po.worker_org_id)), '''')::uuid in each clause its command has'
);
select is_empty(
  $$ select tablename || '.' || policyname from pg_policies
     where schemaname = 'public' and tablename in ('documents', 'jobs', 'extractions', 'llm_calls')
       and roles not in (array['authenticated']::name[], array['po_worker']::name[]) $$,
  'no policy on the four tables applies to any role but authenticated or po_worker (no PUBLIC policy)'
);
select is_empty(
  $$ select schemaname || '.' || tablename || '.' || policyname from pg_policies
     where roles <> array['po_worker']::name[]
       and (coalesce(qual, '') like '%po.worker_org_id%' or coalesce(with_check, '') like '%po.worker_org_id%') $$,
  'no policy for any other role, in any schema, mentions po.worker_org_id'
);

-- ===== fixtures: org A and org B, each with a document/job/extraction/call chain =====
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000015a0', 'Worker A', 'pgtap-worker-a'),
  ('feed0000-0000-4000-8000-0000000015b0', 'Worker B', 'pgtap-worker-b');

create function pg_temp.pgtap_doc(p_id uuid, p_org uuid, p_sha integer)
returns void
language sql
as $$
  insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename)
  values (p_id, p_org, p_org::text || '/' || p_id::text || '/original', 'application/pdf',
          lpad(p_sha::text, 64, '0'), 100, 'po.pdf');
$$;
-- Rows a statement changed, as the caller (RLS hides rows silently).
create function pg_temp.pgtap_rows(p_sql text)
returns bigint
language plpgsql
as $$
declare
  n bigint;
begin
  execute p_sql;
  get diagnostics n = row_count;
  return n;
end;
$$;

-- d1 A extracting + running job, d2 B extracting + running job, d3 A failed, d4 A awaiting
-- upload, d5 A received + queued job, d6 A received, d7 B received + running job (no run yet).
select pg_temp.pgtap_doc(('feed0000-0000-4000-8000-00000d15000' || n)::uuid,
                         case when n in (2, 7) then 'feed0000-0000-4000-8000-0000000015b0'::uuid
                              else 'feed0000-0000-4000-8000-0000000015a0'::uuid end, n)
from generate_series(1, 7) as n;
update public.documents set status = 'received'
where id in ('feed0000-0000-4000-8000-00000d150001', 'feed0000-0000-4000-8000-00000d150002',
             'feed0000-0000-4000-8000-00000d150003', 'feed0000-0000-4000-8000-00000d150005',
             'feed0000-0000-4000-8000-00000d150006', 'feed0000-0000-4000-8000-00000d150007');
update public.documents set status = 'extracting'
where id in ('feed0000-0000-4000-8000-00000d150001', 'feed0000-0000-4000-8000-00000d150002');
update public.documents set status = 'failed', error_code = 'llm_timeout'
where id = 'feed0000-0000-4000-8000-00000d150003';
insert into public.jobs (id, org_id, document_id)
select ('feed0000-0000-4000-8000-00000b15000' || n)::uuid, d.org_id, d.id
from generate_series(1, 7) as n
join public.documents d on d.id = ('feed0000-0000-4000-8000-00000d15000' || n)::uuid
where n in (1, 2, 5, 7);
update public.jobs set status = 'running'
where id in ('feed0000-0000-4000-8000-00000b150001', 'feed0000-0000-4000-8000-00000b150002',
             'feed0000-0000-4000-8000-00000b150007');

-- Acting as po_worker: postgres has ADMIN on it (probe W1); this grant rolls back.
grant po_worker to postgres with inherit false, set true;
-- pgTAP lives in `extensions`; the test calls its functions as po_worker.
grant usage on schema extensions to po_worker;

-- ===== org scoping: unset (a fresh session: the setting was never defined) =====
set local role po_worker;
select ok(
  current_setting('po.worker_org_id', true) is null,
  'precondition: po.worker_org_id is unset in this session'
);
select results_eq(
  $$ select (select count(*) from public.documents), (select count(*) from public.jobs) $$,
  $$ values (0::bigint, 0::bigint) $$,
  'setting unset: po_worker sees no document and no job'
);
reset role;

-- The run rows, as the worker writes them (the extraction id comes from its default).
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000015a0', true);
set local role po_worker;
insert into public.extractions (org_id, document_id, job_id, parse_path) values
  ('feed0000-0000-4000-8000-0000000015a0', 'feed0000-0000-4000-8000-00000d150001',
   'feed0000-0000-4000-8000-00000b150001', 'feed0000-0000-4000-8000-0000000015a0/feed0000-0000-4000-8000-00000d150001/parse.v1.json');
insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
select 'feed0000-0000-4000-8000-0000000015a0', e.id, 'extract', 1, 'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01
from public.extractions e where e.job_id = 'feed0000-0000-4000-8000-00000b150001';
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000015b0', true);
insert into public.extractions (org_id, document_id, job_id, parse_path) values
  ('feed0000-0000-4000-8000-0000000015b0', 'feed0000-0000-4000-8000-00000d150002',
   'feed0000-0000-4000-8000-00000b150002', 'feed0000-0000-4000-8000-0000000015b0/feed0000-0000-4000-8000-00000d150002/parse.v1.json');
insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
select 'feed0000-0000-4000-8000-0000000015b0', e.id, 'extract', 1, 'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01
from public.extractions e where e.job_id = 'feed0000-0000-4000-8000-00000b150002';

-- ===== what po_worker can never touch (org A set) =====
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000015a0', true);
select throws_ok($$ select 1 from public.organizations $$, '42501', null, 'organizations: permission denied');
select throws_ok($$ select 1 from public.memberships $$, '42501', null, 'memberships: permission denied');
select throws_ok($$ select original_filename from public.documents $$, '42501', null, 'documents.original_filename: permission denied');
select throws_ok($$ select sender_email from public.documents $$, '42501', null, 'documents.sender_email: permission denied');
select throws_ok($$ select uploaded_by from public.documents $$, '42501', null, 'documents.uploaded_by: permission denied');
select throws_ok(
  $$ update public.jobs set lock_token = gen_random_uuid() where id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'jobs.lock_token: no UPDATE (only claim_job sets the fencing token)'
);
select throws_ok(
  $$ update public.jobs set locked_by = 'other-worker' where id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'jobs.locked_by: no UPDATE'
);
select throws_ok(
  $$ update public.jobs set locked_at = now() where id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'jobs.locked_at: no UPDATE'
);
select throws_ok(
  $$ update public.extractions set parse_path = 'x' where job_id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'extractions.parse_path: no UPDATE'
);
select throws_ok(
  $$ update public.extractions set org_id = 'feed0000-0000-4000-8000-0000000015b0' where job_id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'extractions.org_id: no UPDATE'
);
select throws_ok(
  $$ update public.extractions set document_id = 'feed0000-0000-4000-8000-00000d150005' where job_id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'extractions.document_id: no UPDATE'
);
select throws_ok(
  $$ update public.extractions set job_id = 'feed0000-0000-4000-8000-00000b150005' where job_id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'extractions.job_id: no UPDATE'
);
select throws_ok(
  $$ update public.extractions set created_at = now() where job_id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', null, 'extractions.created_at: no UPDATE'
);
select throws_ok(
  $$ update public.documents set org_id = 'feed0000-0000-4000-8000-0000000015b0' where id = 'feed0000-0000-4000-8000-00000d150006' $$,
  '42501', null, 'documents.org_id: no UPDATE'
);
select throws_ok($$ delete from public.jobs $$, '42501', null, 'jobs: no DELETE');
select throws_ok($$ delete from public.documents $$, '42501', null, 'documents: no DELETE');
select throws_ok($$ delete from public.extractions $$, '42501', null, 'extractions: no DELETE');
select throws_ok($$ delete from public.llm_calls $$, '42501', null, 'llm_calls: no DELETE');
select throws_ok($$ truncate public.jobs $$, '42501', null, 'jobs: no TRUNCATE');
select throws_ok($$ truncate public.documents $$, '42501', null, 'documents: no TRUNCATE');
select throws_ok($$ truncate public.extractions $$, '42501', null, 'extractions: no TRUNCATE');
select throws_ok($$ truncate public.llm_calls $$, '42501', null, 'llm_calls: no TRUNCATE');
-- `set role authenticated` can't be tested here: SET ROLE is checked against the session
-- user (postgres). The membership checks above pin the cause; a real po_worker login proves
-- the refusal (apps/api/tests/worker/test_org_scope_integration.py).
select throws_ok(
  $$ select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d150099', 'feed0000-0000-4000-8000-0000000015a0', 99) $$,
  '42501', null, 'documents: no INSERT (register_document only)'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id)
     values ('feed0000-0000-4000-8000-0000000015a0', 'feed0000-0000-4000-8000-00000d150006') $$,
  '42501', null, 'jobs: no INSERT (confirm_upload and admin_rerun_document only)'
);
select throws_ok(
  $$ insert into public.extractions (id, org_id, document_id, job_id, parse_path)
     values ('feed0000-0000-4000-8000-00000e150099', 'feed0000-0000-4000-8000-0000000015a0',
             'feed0000-0000-4000-8000-00000d150005', 'feed0000-0000-4000-8000-00000b150005', 'p') $$,
  '42501', null, 'extractions.id: no INSERT (the default chooses it)'
);

-- ===== org scoping =====
select set_config('po.worker_org_id', '', true);
select is(
  (select (select count(*) from public.documents) + (select count(*) from public.jobs)
        + (select count(*) from public.extractions) + (select count(*) from public.llm_calls)),
  0::bigint,
  'setting empty: po_worker sees nothing on any of the four tables'
);
select is(
  pg_temp.pgtap_rows($$ update public.jobs set attempts = attempts $$),
  0::bigint,
  'setting empty: an UPDATE changes nothing'
);
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000015a0', true);
select results_eq(
  $$ select s.t collate "C", s.o
     from (select 'documents'::text as t, d.org_id as o from public.documents d
           union all select 'extractions', e.org_id from public.extractions e
           union all select 'jobs', j.org_id from public.jobs j
           union all select 'llm_calls', l.org_id from public.llm_calls l) as s
     where s.o in ('feed0000-0000-4000-8000-0000000015a0', 'feed0000-0000-4000-8000-0000000015b0')
     group by 1, 2
     order by 1 $$,
  $$ values ('documents'::text collate "C", 'feed0000-0000-4000-8000-0000000015a0'::uuid),
            ('extractions', 'feed0000-0000-4000-8000-0000000015a0'),
            ('jobs', 'feed0000-0000-4000-8000-0000000015a0'),
            ('llm_calls', 'feed0000-0000-4000-8000-0000000015a0') $$,
  'org A set: po_worker sees org A''s rows only, on each of the four tables'
);
select is(
  pg_temp.pgtap_rows($$ update public.jobs set attempts = 2 where id = 'feed0000-0000-4000-8000-00000b150002' $$),
  0::bigint,
  'org A set: an UPDATE of org B''s job changes 0 rows'
);
select is(
  pg_temp.pgtap_rows($$ update public.documents set page_count = 9 where id = 'feed0000-0000-4000-8000-00000d150002' $$),
  0::bigint,
  'org A set: an UPDATE of org B''s document changes 0 rows'
);
select is(
  pg_temp.pgtap_rows($$ update public.extractions set model = 'x' where job_id = 'feed0000-0000-4000-8000-00000b150002' $$),
  0::bigint,
  'org A set: an UPDATE of org B''s extraction changes 0 rows'
);
select is(
  pg_temp.pgtap_rows($$ update public.documents set page_count = 2 where id = 'feed0000-0000-4000-8000-00000d150001' $$),
  1::bigint,
  'org A set: an UPDATE of org A''s own document changes it'
);
select throws_ok(
  $$ insert into public.extractions (org_id, document_id, job_id, parse_path)
     values ('feed0000-0000-4000-8000-0000000015b0', 'feed0000-0000-4000-8000-00000d150007',
             'feed0000-0000-4000-8000-00000b150007', 'p') $$,
  '42501', null, 'org A set: inserting an org B extraction violates the policy'
);
select throws_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd)
     select 'feed0000-0000-4000-8000-0000000015b0', 'feed0000-0000-4000-8000-00000e150099', 'extract', 2, 'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01 $$,
  '42501', null, 'org A set: inserting an org B llm_call violates the policy'
);
select lives_ok(
  $$ insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, reserve_usd, fenced)
     select 'feed0000-0000-4000-8000-0000000015a0', e.id, 'extract', 2, 'anthropic', 'model-x', 'extract_po/v2', 'ok', 0.01, true
     from public.extractions e where e.job_id = 'feed0000-0000-4000-8000-00000b150001' $$,
  'org A set: a fenced llm_call for org A is stored (ADR 0013 "the one write a stale run still makes")'
);
select set_config('po.worker_org_id', 'not-a-uuid', true);
select throws_ok(
  $$ select 1 from public.jobs $$,
  '22P02', null, 'a malformed setting fails the query, it never widens it'
);
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000015a0', true);

-- ===== trigger role paths refused to po_worker (OD22; the definers pass them) =====
select throws_ok(
  $$ update public.documents set status = 'received', error_code = null where id = 'feed0000-0000-4000-8000-00000d150003' $$,
  '23514', 'status transition not allowed', 'po_worker: document failed -> received is refused (admin_rerun_document only)'
);
select throws_ok(
  $$ update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d150004' $$,
  '23514', 'status transition not allowed', 'po_worker: document awaiting_upload -> received is refused (confirm_upload only)'
);
select throws_ok(
  $$ update public.documents set status = 'failed', error_code = 'llm_timeout' where id = 'feed0000-0000-4000-8000-00000d150004' $$,
  '23514', 'status transition not allowed', 'po_worker: document awaiting_upload -> failed is refused (confirm_upload only)'
);
select throws_ok(
  $$ update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-00000b150005' $$,
  '23514', 'status transition not allowed', 'po_worker: job queued -> running is refused (claim_job only)'
);
select throws_ok(
  $$ update public.documents set status = 'failed', error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000d150006' $$,
  '42501', 'status change not allowed for this role', 'po_worker: a document lease_expired is refused (claim_job only)'
);
select throws_ok(
  $$ update public.documents set status = 'failed', error_code = 'upload_mismatch' where id = 'feed0000-0000-4000-8000-00000d150006' $$,
  '42501', 'status change not allowed for this role', 'po_worker: a document upload_mismatch is refused (confirm_upload only)'
);
select throws_ok(
  $$ update public.jobs set status = 'failed', last_error = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', 'status change not allowed for this role', 'po_worker: a job lease_expired is refused'
);
select throws_ok(
  $$ update public.extractions set status = 'failed', error_code = 'lease_expired' where job_id = 'feed0000-0000-4000-8000-00000b150001' $$,
  '42501', 'status change not allowed for this role', 'po_worker: an extraction lease_expired is refused'
);
reset role;

select * from finish();
rollback;
