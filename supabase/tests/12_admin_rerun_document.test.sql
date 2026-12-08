-- M1 PR 10: private.admin_rerun_document (ADR 0014 "Operator re-run", qa N3): the only
-- failed -> received path, owner-only, audited; P0422 / P0400 refusals.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(19);

-- D4 helper (M1 PR 10 plan): temporary po_worker to create the old extraction.
do $$
begin
  if not exists (select 1 from pg_catalog.pg_roles where rolname = 'po_worker') then
    create role po_worker nologin;
  end if;
end;
$$;
grant po_worker to postgres with inherit false, set true;
grant usage on schema extensions to po_worker;
grant select, insert, update on public.extractions to po_worker;
create policy pgtap_tmp_worker on public.extractions to po_worker using (true) with check (true);

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000001201', 'owner1201@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000012a0', 'Rerun A', 'pgtap-rerun-a');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000012a0', 'feed0000-0000-4000-8000-000000001201', 'owner');

-- d01 failed by the worker (old job and extraction failed), d02 received, d03 failed
-- upload_mismatch, d04 failed with a job still queued.
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
select v.id, 'feed0000-0000-4000-8000-0000000012a0',
       'feed0000-0000-4000-8000-0000000012a0/' || v.id::text || '/original',
       'application/pdf', lpad(n::text, 64, '0'), 100, 'po.pdf', 'feed0000-0000-4000-8000-000000001201'
from generate_series(1, 4) as n
cross join lateral (select ('feed0000-0000-4000-8000-00000d12010' || n)::uuid as id) as v;
update public.documents set status = 'received'
where id in ('feed0000-0000-4000-8000-00000d120101', 'feed0000-0000-4000-8000-00000d120102',
             'feed0000-0000-4000-8000-00000d120104');
insert into public.jobs (id, org_id, document_id) values
  ('feed0000-0000-4000-8000-00000b120101', 'feed0000-0000-4000-8000-0000000012a0', 'feed0000-0000-4000-8000-00000d120101'),
  ('feed0000-0000-4000-8000-00000b120104', 'feed0000-0000-4000-8000-0000000012a0', 'feed0000-0000-4000-8000-00000d120104');
update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-00000b120101';
update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d120101';
set local role po_worker;
insert into public.extractions (id, org_id, document_id, job_id, parse_path) values
  ('feed0000-0000-4000-8000-00000e120101', 'feed0000-0000-4000-8000-0000000012a0',
   'feed0000-0000-4000-8000-00000d120101', 'feed0000-0000-4000-8000-00000b120101', 'p');
update public.extractions set status = 'failed', error_code = 'llm_refusal'
where id = 'feed0000-0000-4000-8000-00000e120101';
reset role;
update public.jobs set status = 'failed', last_error = 'llm_refusal' where id = 'feed0000-0000-4000-8000-00000b120101';
update public.documents set status = 'failed', error_code = 'llm_refusal' where id = 'feed0000-0000-4000-8000-00000d120101';
update public.documents set status = 'failed', error_code = 'upload_mismatch' where id = 'feed0000-0000-4000-8000-00000d120103';
update public.documents set status = 'failed', error_code = 'llm_timeout' where id = 'feed0000-0000-4000-8000-00000d120104';

-- ===== no client may call it =====
select ok(
  not has_function_privilege('authenticated', 'private.admin_rerun_document(uuid,text,text)', 'EXECUTE')
  and not has_function_privilege('service_role', 'private.admin_rerun_document(uuid,text,text)', 'EXECUTE')
  and not has_function_privilege('anon', 'private.admin_rerun_document(uuid,text,text)', 'EXECUTE')
  and not has_function_privilege('po_api', 'private.admin_rerun_document(uuid,text,text)', 'EXECUTE'),
  'no client role has EXECUTE'
);
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001201","role":"authenticated"}', true);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', 'owner', 'my own org') $$,
  '42501', null, 'an org owner (authenticated) cannot call it'
);
reset role;
set local role service_role;
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', 'ops', 'service role try') $$,
  '42501', null, 'service_role cannot call it'
);
reset role;

-- ===== actor and reason bounds (P0400) =====
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', '', 'retry after outage') $$,
  'P0400', 'invalid input', 'an empty actor is refused'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', repeat('a', 201), 'retry after outage') $$,
  'P0400', 'invalid input', 'a 201-character actor is refused'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', 'ops', ' ab ') $$,
  'P0400', 'invalid input', 'a 2-character reason (after trimming) is refused'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', 'ops', repeat('r', 501)) $$,
  'P0400', 'invalid input', 'a 501-character reason is refused'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', null, 'retry after outage') $$,
  'P0400', 'invalid input', 'a null actor is refused'
);

-- ===== not rerunnable (P0422) =====
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120102', 'ops', 'retry after outage') $$,
  'P0422', 'not rerunnable', 'a received document is refused'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120103', 'ops', 'retry after outage') $$,
  'P0422', 'not rerunnable', 'an upload_mismatch document is refused (upload it again instead)'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120104', 'ops', 'retry after outage') $$,
  'P0422', 'not rerunnable', 'a document with a live job is refused'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d1201ff', 'ops', 'retry after outage') $$,
  'P0422', 'not rerunnable', 'a nonexistent document is refused (Q-PR10-14)'
);
select is_empty(
  $$ select 1 from private.admin_audit_log where action = 'rerun_document' $$,
  'no refusal wrote an audit row'
);

-- ===== success =====
-- Called in its own statement: a join in the same statement wouldn't see the new job.
create temporary table pgtap_rerun on commit drop as
select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d120101', ' ops@po-agent.test ',
                                           ' Provider outage, retry ');
select results_eq(
  $$ select r.document_id, j.status, j.attempts, j.id <> 'feed0000-0000-4000-8000-00000b120101'
     from pgtap_rerun r
     join public.jobs j on j.id = r.job_id $$,
  $$ values ('feed0000-0000-4000-8000-00000d120101'::uuid, 'queued'::text, 0, true) $$,
  'returns the document and its new queued job'
);
select results_eq(
  $$ select status, error_code from public.documents where id = 'feed0000-0000-4000-8000-00000d120101' $$,
  $$ values ('received'::text, null::text) $$,
  'the document is received again, its error_code cleared'
);
select results_eq(
  $$ select status, error_code from public.extractions where id = 'feed0000-0000-4000-8000-00000e120101' $$,
  $$ values ('failed'::text, 'llm_refusal'::text) $$,
  'the old extraction stays failed'
);
select results_eq(
  $$ select action, actor, reason, org_id, target_user_id, details from private.admin_audit_log
     where action = 'rerun_document' $$,
  $$ values ('rerun_document'::text, 'ops@po-agent.test'::text, 'Provider outage, retry'::text,
             'feed0000-0000-4000-8000-0000000012a0'::uuid, null::uuid,
             '{"document_id": "feed0000-0000-4000-8000-00000d120101"}'::jsonb) $$,
  'one audit row: action, trimmed actor and reason, org, the document in details'
);

-- ===== the audit log's action check =====
select throws_ok(
  $$ insert into private.admin_audit_log (action, actor, reason) values ('drop_everything', 'ops', 'not real') $$,
  '23514', null, 'the audit log still refuses an unknown action'
);
select lives_ok(
  $$ insert into private.admin_audit_log (action, actor, reason) values ('add_member', 'ops', 'still allowed') $$,
  'add_member stays allowed'
);

select * from finish();
rollback;
