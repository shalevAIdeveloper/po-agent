-- M1 PR 10: public.documents and public.jobs (ADR 0014): columns, checks, composite FKs,
-- the live-job index, RLS and grants, the status and insert triggers, org deletion.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(101);

-- ---------------------------------------------------------------------------
-- The worker cases run as the real po_worker (M1 PR 11, plan D3): its real grants and
-- org-scoped policies, with po.worker_org_id set as the worker sets it. postgres has ADMIN
-- on po_worker (probe W1); this membership rolls back with the test.
-- ---------------------------------------------------------------------------
grant po_worker to postgres with inherit false, set true;
-- pgTAP lives in `extensions`; the test calls its functions as po_worker.
grant usage on schema extensions to po_worker;

-- ---------------------------------------------------------------------------
-- Fixtures: org A (owner, admin, two reviewers), org B (one reviewer), org C (the
-- deletion chain).
-- ---------------------------------------------------------------------------
insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000000701', 'owner701@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000702', 'admin702@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000703', 'reviewer703@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000704', 'reviewer704@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000705', 'reviewer705@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000007a0', 'Docs A', 'pgtap-docs-a'),
  ('feed0000-0000-4000-8000-0000000007b0', 'Docs B', 'pgtap-docs-b'),
  ('feed0000-0000-4000-8000-0000000007c0', 'Docs C', 'pgtap-docs-c');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-000000000701', 'owner'),
  ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-000000000702', 'admin'),
  ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-000000000703', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-000000000704', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000007b0', 'feed0000-0000-4000-8000-000000000705', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000007c0', 'feed0000-0000-4000-8000-000000000701', 'owner');

-- A document as register_document would insert it (current_user postgres, awaiting_upload).
create function pg_temp.pgtap_doc(p_id uuid, p_org uuid, p_sha integer, p_by uuid)
returns void
language sql
as $$
  insert into public.documents
    (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
  values
    (p_id, p_org, p_org::text || '/' || p_id::text || '/original', 'application/pdf',
     lpad(p_sha::text, 64, '0'), 100, 'po.pdf', p_by);
$$;

-- RLS fixtures in A: d01 reviewer703 received, d02 reviewer703 pending, d03 reviewer704
-- pending, d04 reviewer704 received; in B: d05 received.
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070001', 'feed0000-0000-4000-8000-0000000007a0', 1, 'feed0000-0000-4000-8000-000000000703');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070002', 'feed0000-0000-4000-8000-0000000007a0', 2, 'feed0000-0000-4000-8000-000000000703');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070003', 'feed0000-0000-4000-8000-0000000007a0', 3, 'feed0000-0000-4000-8000-000000000704');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070004', 'feed0000-0000-4000-8000-0000000007a0', 4, 'feed0000-0000-4000-8000-000000000704');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070005', 'feed0000-0000-4000-8000-0000000007b0', 5, 'feed0000-0000-4000-8000-000000000705');
update public.documents set status = 'received'
where id in ('feed0000-0000-4000-8000-00000d070001', 'feed0000-0000-4000-8000-00000d070004',
             'feed0000-0000-4000-8000-00000d070005');

-- Status-guard fixtures in A, all by the owner.
select pg_temp.pgtap_doc(('feed0000-0000-4000-8000-00000d0700' || n)::uuid,
                         'feed0000-0000-4000-8000-0000000007a0', n, 'feed0000-0000-4000-8000-000000000701')
from unnest(array[11, 12, 13, 14, 15, 21, 22, 23, 24, 25, 31, 32]) as n;

-- The worker's cases are in org A (the deletion chain below switches to org C).
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000007a0', true);

-- ===== columns and keys =====
select results_eq(
  $$ select column_name::text collate "default", data_type::text collate "default", is_nullable::text collate "default"
     from information_schema.columns
     where table_schema = 'public' and table_name = 'documents'
     order by ordinal_position $$,
  $$ values
     ('id', 'uuid', 'NO'), ('org_id', 'uuid', 'NO'), ('source', 'text', 'NO'),
     ('storage_path', 'text', 'NO'), ('mime', 'text', 'NO'), ('sha256', 'text', 'NO'),
     ('size_bytes', 'bigint', 'NO'), ('original_filename', 'text', 'NO'),
     ('sender_email', 'text', 'YES'), ('page_count', 'integer', 'YES'),
     ('uploaded_by', 'uuid', 'YES'), ('status', 'text', 'NO'), ('error_code', 'text', 'YES'),
     ('received_at', 'timestamp with time zone', 'NO'),
     ('created_at', 'timestamp with time zone', 'NO'),
     ('updated_at', 'timestamp with time zone', 'NO') $$,
  'documents has exactly ADR 0014''s columns'
);
select results_eq(
  $$ select column_name::text collate "default", data_type::text collate "default", is_nullable::text collate "default"
     from information_schema.columns
     where table_schema = 'public' and table_name = 'jobs'
     order by ordinal_position $$,
  $$ values
     ('id', 'uuid', 'NO'), ('org_id', 'uuid', 'NO'), ('document_id', 'uuid', 'NO'),
     ('type', 'text', 'NO'), ('status', 'text', 'NO'), ('attempts', 'integer', 'NO'),
     ('max_attempts', 'integer', 'NO'), ('run_after', 'timestamp with time zone', 'NO'),
     ('locked_at', 'timestamp with time zone', 'YES'), ('locked_by', 'text', 'YES'),
     ('lock_token', 'uuid', 'YES'), ('last_error', 'text', 'YES'),
     ('created_at', 'timestamp with time zone', 'NO'),
     ('updated_at', 'timestamp with time zone', 'NO'),
     ('requeues', 'integer', 'NO') $$,
  'jobs has exactly ADR 0014''s columns plus requeues (M1 PR 12; no payload, sec L8)'
);
select results_eq(
  $$ select c.conrelid::regclass::text collate "default",
            array_agg(a.attname::text collate "default" order by k.ord)
     from pg_constraint c
     cross join lateral unnest(c.conkey) with ordinality as k (attnum, ord)
     join pg_attribute a on a.attrelid = c.conrelid and a.attnum = k.attnum
     where c.contype = 'u' and c.conrelid in ('public.documents'::regclass, 'public.jobs'::regclass)
     group by c.oid, c.conrelid
     order by 1, 2 $$,
  $$ values ('documents', array['org_id', 'id']), ('documents', array['org_id', 'sha256']),
            ('jobs', array['org_id', 'id']) $$,
  'unique (org_id, id) on both; unique (org_id, sha256) on documents (Q10)'
);
select results_eq(
  $$ select c.confrelid::regclass::text collate "default", c.confdeltype::text collate "default",
            array_agg(a.attname::text collate "default" order by k.ord)
     from pg_constraint c
     cross join lateral unnest(c.conkey) with ordinality as k (attnum, ord)
     join pg_attribute a on a.attrelid = c.conrelid and a.attnum = k.attnum
     where c.contype = 'f' and c.conrelid = 'public.jobs'::regclass
     group by c.oid, c.confrelid, c.confdeltype
     order by 1 $$,
  $$ values ('documents', 'a', array['org_id', 'document_id']),
            ('organizations', 'c', array['org_id']) $$,
  'jobs references documents by (org_id, document_id), NO ACTION; the org on delete cascade'
);
select results_eq(
  $$ select c.confrelid::regclass::text collate "default", c.confdeltype::text collate "default",
            array_agg(a.attname::text collate "default" order by k.ord)
     from pg_constraint c
     cross join lateral unnest(c.conkey) with ordinality as k (attnum, ord)
     join pg_attribute a on a.attrelid = c.conrelid and a.attnum = k.attnum
     where c.contype = 'f' and c.conrelid = 'public.documents'::regclass
     group by c.oid, c.confrelid, c.confdeltype
     order by 1 $$,
  $$ values ('auth.users', 'n', array['uploaded_by']),
            ('organizations', 'c', array['org_id']) $$,
  'documents: org on delete cascade, uploaded_by on delete set null'
);

-- ===== document checks =====
select throws_ok(
  $$ select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070090', 'feed0000-0000-4000-8000-0000000007a0', 1, null) $$,
  '23505', null, 'the same sha256 twice in one org is refused (Q10)'
);
select lives_ok(
  $$ select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070091', 'feed0000-0000-4000-8000-0000000007b0', 1, null) $$,
  'the same sha256 in another org is a new document (Q10)'
);
select throws_ok(
  $$ update public.documents set sha256 = repeat('A', 64) where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'sha256 must be lower-case hex'
);
select throws_ok(
  $$ update public.documents set sha256 = repeat('a', 63) where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'sha256 must be 64 characters'
);
select throws_ok(
  $$ update public.documents set mime = 'text/html' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'mime must be one of the six upload types'
);
select throws_ok(
  $$ update public.documents set size_bytes = 0 where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'size_bytes must be at least 1'
);
select throws_ok(
  $$ update public.documents set size_bytes = 20971521 where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'size_bytes must be at most 20971520'
);
select lives_ok(
  $$ update public.documents set size_bytes = 20971520 where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  'size_bytes 20971520 is allowed'
);
select throws_ok(
  $$ update public.documents set original_filename = '' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'an empty filename is refused'
);
select throws_ok(
  $$ update public.documents set original_filename = repeat('x', 256) where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'a filename over 255 characters is refused'
);
select throws_ok(
  $$ update public.documents set original_filename = 'a' || chr(10) || 'b.pdf' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'a filename with a control character is refused'
);
select throws_ok(
  $$ update public.documents set page_count = 0 where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'page_count must be null or at least 1'
);
select throws_ok(
  $$ update public.documents set source = 'fax' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'source is upload or email'
);
select throws_ok(
  $$ update public.documents set status = 'failed' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'a failed document must have an error_code'
);
select throws_ok(
  $$ update public.documents set status = 'received', error_code = 'llm_timeout' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'a received document has no error_code'
);
select throws_ok(
  $$ update public.documents set status = 'failed', error_code = 'Bad-Code' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', null, 'error_code must match ^[a-z_]{1,64}$ (sec N8)'
);

-- ===== RLS and grants =====
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000703","role":"authenticated"}', true);
select results_eq(
  $$ select id from public.documents
     where id in ('feed0000-0000-4000-8000-00000d070001', 'feed0000-0000-4000-8000-00000d070002',
                  'feed0000-0000-4000-8000-00000d070003', 'feed0000-0000-4000-8000-00000d070004',
                  'feed0000-0000-4000-8000-00000d070005')
     order by id $$,
  $$ values ('feed0000-0000-4000-8000-00000d070001'::uuid), ('feed0000-0000-4000-8000-00000d070002'::uuid),
            ('feed0000-0000-4000-8000-00000d070004'::uuid) $$,
  'a reviewer sees the org''s received documents and their own pending one, not another member''s pending one (sec N1)'
);
select throws_ok(
  $$ select 1 from public.jobs $$,
  '42501', null, 'jobs: authenticated has no SELECT'
);
select throws_ok(
  $$ insert into public.documents (org_id, storage_path, mime, sha256, size_bytes, original_filename)
     values ('feed0000-0000-4000-8000-0000000007a0', 'x', 'application/pdf', repeat('b', 64), 1, 'x.pdf') $$,
  '42501', null, 'documents: no client INSERT'
);
select throws_ok(
  $$ update public.documents set page_count = 2 where id = 'feed0000-0000-4000-8000-00000d070001' $$,
  '42501', null, 'documents: no client UPDATE'
);
select throws_ok(
  $$ delete from public.documents where id = 'feed0000-0000-4000-8000-00000d070001' $$,
  '42501', null, 'documents: no client DELETE'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070001') $$,
  '42501', null, 'jobs: no client INSERT'
);
select throws_ok(
  $$ update public.jobs set attempts = 0 $$,
  '42501', null, 'jobs: no client UPDATE'
);
select throws_ok(
  $$ delete from public.jobs $$,
  '42501', null, 'jobs: no client DELETE'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000704","role":"authenticated"}', true);
select results_eq(
  $$ select id from public.documents
     where id in ('feed0000-0000-4000-8000-00000d070002', 'feed0000-0000-4000-8000-00000d070003')
     order by id $$,
  $$ values ('feed0000-0000-4000-8000-00000d070003'::uuid) $$,
  'the other reviewer sees only their own pending document'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000705","role":"authenticated"}', true);
select results_eq(
  $$ select id from public.documents
     where org_id in ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-0000000007b0')
     order by id $$,
  $$ values ('feed0000-0000-4000-8000-00000d070005'::uuid) $$,
  'org B''s reviewer sees only org B''s document, nothing of org A'
);
select set_config('request.jwt.claims', '{"role":"authenticated"}', true);
select is_empty(
  $$ select 1 from public.documents $$,
  'no sub claim: no documents'
);
reset role;

select ok(
  not has_table_privilege('authenticated', 'public.jobs', 'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')
  and not has_any_column_privilege('authenticated', 'public.jobs', 'SELECT, INSERT, UPDATE, REFERENCES'),
  'jobs: authenticated holds no privilege at all'
);
select is_empty(
  $$ select t.relname || ' -> ' || r.rolname
     from (values ('documents'), ('jobs')) as t (relname)
     cross join (values ('anon'), ('authenticated'), ('service_role'), ('po_api')) as r (rolname)
     where has_table_privilege(r.rolname, ('public.' || t.relname)::regclass, 'INSERT, UPDATE, DELETE, TRUNCATE')
        or has_any_column_privilege(r.rolname, ('public.' || t.relname)::regclass, 'INSERT, UPDATE') $$,
  'documents, jobs: no client role can write (no service_role grant either, Q-PR10-11)'
);
-- Since 20261220132104 authenticated has a column list, not the table (pgTAP 20 pins it).
select ok(
  has_any_column_privilege('authenticated', 'public.documents', 'SELECT')
  and not has_any_column_privilege('service_role', 'public.documents', 'SELECT')
  and not has_any_column_privilege('anon', 'public.documents', 'SELECT'),
  'documents: SELECT for authenticated only (a column list: pgTAP 20)'
);
select results_eq(
  $$ select policyname::text collate "default", cmd::text collate "default", roles::text collate "default" from pg_policies
     where schemaname = 'public' and tablename in ('documents', 'jobs')
       and roles <> array['po_worker']::name[]
     order by 1 $$,
  $$ values ('documents_select_member', 'SELECT', '{authenticated}') $$,
  'documents has one SELECT policy for authenticated; jobs has none (po_worker''s: pgTAP 15)'
);

-- ===== document status guard, as postgres (the definer functions and the operator) =====
select lives_ok(
  $$ update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d070011' $$,
  'postgres: document awaiting_upload -> received'
);
select lives_ok(
  $$ update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d070011' $$,
  'postgres: document received -> extracting'
);
select lives_ok(
  $$ update public.documents set status = 'extracted' where id = 'feed0000-0000-4000-8000-00000d070011' $$,
  'postgres: document extracting -> extracted'
);
select throws_ok(
  $$ update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d070011' $$,
  '23514', 'status transition not allowed', 'postgres: document extracted -> received is refused'
);
select lives_ok(
  $$ update public.documents set status = 'failed', error_code = 'upload_mismatch' where id = 'feed0000-0000-4000-8000-00000d070012' $$,
  'postgres: document awaiting_upload -> failed (upload_mismatch)'
);
select throws_ok(
  $$ update public.documents set status = 'extracting', error_code = null where id = 'feed0000-0000-4000-8000-00000d070012' $$,
  '23514', 'status transition not allowed', 'postgres: document failed -> extracting is refused'
);
select lives_ok(
  $$ update public.documents set status = 'received', error_code = null where id = 'feed0000-0000-4000-8000-00000d070012' $$,
  'postgres: document failed -> received (the audited re-run)'
);
select lives_ok(
  $$ update public.documents set status = 'failed', error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000d070012' $$,
  'postgres: document received -> failed (lease_expired, claim_job)'
);
update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d070013';
update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d070013';
select lives_ok(
  $$ update public.documents set status = 'failed', error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000d070013' $$,
  'postgres: document extracting -> failed (lease_expired, claim_job)'
);
select throws_ok(
  $$ update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d070014' $$,
  '23514', 'status transition not allowed', 'postgres: document awaiting_upload -> extracting is refused'
);
update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d070015';
update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d070015';
select lives_ok(
  $$ update public.documents set page_count = 3 where id = 'feed0000-0000-4000-8000-00000d070015' $$,
  'an extracting document''s page_count can change (same status)'
);
select lives_ok(
  $$ update public.documents set error_code = 'spend_limit_reached' where id = 'feed0000-0000-4000-8000-00000d070015' $$,
  'an extracting document may carry spend_limit_reached'
);
select throws_ok(
  $$ update public.documents set error_code = 'llm_timeout' where id = 'feed0000-0000-4000-8000-00000d070015' $$,
  '23514', null, 'an extracting document carries no other code'
);

-- ===== document status guard, as po_worker (org A) =====
update public.documents set status = 'received'
where id in ('feed0000-0000-4000-8000-00000d070021', 'feed0000-0000-4000-8000-00000d070022',
             'feed0000-0000-4000-8000-00000d070023', 'feed0000-0000-4000-8000-00000d070024');
update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d070023';

set local role po_worker;
select lives_ok(
  $$ update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d070021' $$,
  'po_worker: document received -> extracting'
);
select lives_ok(
  $$ update public.documents set error_code = 'spend_limit_reached' where id = 'feed0000-0000-4000-8000-00000d070021' $$,
  'po_worker: an extracting document deferred by the spend cap (same status)'
);
select lives_ok(
  $$ update public.documents set status = 'extracted', error_code = null where id = 'feed0000-0000-4000-8000-00000d070021' $$,
  'po_worker: document extracting -> extracted'
);
select lives_ok(
  $$ update public.documents set status = 'failed', error_code = 'llm_timeout' where id = 'feed0000-0000-4000-8000-00000d070022' $$,
  'po_worker: document received -> failed'
);
select lives_ok(
  $$ update public.documents set status = 'failed', error_code = 'schema_validation_failed' where id = 'feed0000-0000-4000-8000-00000d070023' $$,
  'po_worker: document extracting -> failed'
);
select throws_ok(
  $$ update public.documents set status = 'received', error_code = null where id = 'feed0000-0000-4000-8000-00000d070022' $$,
  '23514', 'status transition not allowed', 'po_worker: document failed -> received is refused (operator only)'
);
select throws_ok(
  $$ update public.documents set error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000d070022' $$,
  '42501', 'status change not allowed for this role', 'po_worker: lease_expired is refused even without a status change (Q-PR10-9)'
);
select throws_ok(
  $$ update public.documents set status = 'failed', error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000d070024' $$,
  '42501', 'status change not allowed for this role', 'po_worker: -> failed with lease_expired is refused'
);
select throws_ok(
  $$ update public.documents set status = 'failed', error_code = 'upload_mismatch' where id = 'feed0000-0000-4000-8000-00000d070024' $$,
  '42501', 'status change not allowed for this role', 'po_worker: -> failed with upload_mismatch is refused'
);
select throws_ok(
  $$ update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d070025' $$,
  '23514', 'status transition not allowed', 'po_worker: document awaiting_upload -> received is refused (confirm_upload only)'
);
select lives_ok(
  $$ update public.documents set status = 'extracting', page_count = 3 where id = 'feed0000-0000-4000-8000-00000d070015' $$,
  'po_worker: status set to its own value (extracting) along with page_count passes'
);
reset role;

-- ===== jobs, as postgres =====
insert into public.jobs (id, org_id, document_id) values
  ('feed0000-0000-4000-8000-0000000b0701', 'feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070011'),
  ('feed0000-0000-4000-8000-0000000b0702', 'feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070012'),
  ('feed0000-0000-4000-8000-0000000b0703', 'feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070013'),
  ('feed0000-0000-4000-8000-0000000b0704', 'feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070021'),
  ('feed0000-0000-4000-8000-0000000b0705', 'feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070022'),
  ('feed0000-0000-4000-8000-0000000b0706', 'feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070023'),
  ('feed0000-0000-4000-8000-0000000b0707', 'feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070024');
select results_eq(
  $$ select type, status, attempts, max_attempts, locked_at, locked_by, lock_token, last_error,
            run_after <= now()
     from public.jobs where id = 'feed0000-0000-4000-8000-0000000b0701' $$,
  $$ values ('extract_document'::text, 'queued'::text, 0, 3, null::timestamptz, null::text, null::uuid, null::text, true) $$,
  'a new job: extract_document, queued, 0 of 3 attempts, unlocked, due now'
);
select lives_ok(
  $$ update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b0701' $$,
  'postgres: job queued -> running (claim_job)'
);
select lives_ok(
  $$ update public.jobs set status = 'succeeded' where id = 'feed0000-0000-4000-8000-0000000b0701' $$,
  'postgres: job running -> succeeded'
);
select throws_ok(
  $$ update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b0701' $$,
  '23514', 'status transition not allowed', 'postgres: job succeeded -> running is refused'
);
update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b0702';
select lives_ok(
  $$ update public.jobs set status = 'queued' where id = 'feed0000-0000-4000-8000-0000000b0702' $$,
  'postgres: job running -> queued'
);
update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b0702';
select lives_ok(
  $$ update public.jobs set status = 'failed', last_error = 'lease_expired' where id = 'feed0000-0000-4000-8000-0000000b0702' $$,
  'postgres: job running -> failed (lease_expired, claim_job)'
);
select throws_ok(
  $$ update public.jobs set status = 'queued' where id = 'feed0000-0000-4000-8000-0000000b0702' $$,
  '23514', 'status transition not allowed', 'postgres: job failed -> queued is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'succeeded' where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', 'status transition not allowed', 'postgres: job queued -> succeeded is refused'
);

-- live-job index: at most one queued/running job per document
select throws_ok(
  $$ insert into public.jobs (org_id, document_id)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070013') $$,
  '23505', null, 'a second queued job for the same document is refused'
);
select lives_ok(
  $$ insert into public.jobs (org_id, document_id)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070012') $$,
  'a new job after the first one failed is allowed'
);

-- composite FK: a job can't point at another org's document (sec M2)
select throws_ok(
  $$ insert into public.jobs (org_id, document_id)
     values ('feed0000-0000-4000-8000-0000000007b0', 'feed0000-0000-4000-8000-00000d070014') $$,
  '23503', null, 'a job in org B referencing org A''s document is refused'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070005') $$,
  '23503', null, 'a job in org A referencing org B''s document is refused'
);

-- job checks
select throws_ok(
  $$ update public.jobs set attempts = 4 where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', null, 'attempts may not exceed max_attempts'
);
select throws_ok(
  $$ update public.jobs set attempts = -1 where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', null, 'attempts may not be negative'
);
select throws_ok(
  $$ update public.jobs set max_attempts = 0, attempts = 0 where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', null, 'max_attempts is at least 1'
);
select throws_ok(
  $$ update public.jobs set max_attempts = 11 where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', null, 'max_attempts is at most 10'
);
select throws_ok(
  $$ update public.jobs set locked_by = 'Worker_1' where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', null, 'locked_by must match ^[a-z0-9-]{1,64}$'
);
select throws_ok(
  $$ update public.jobs set last_error = 'Bad Code' where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', null, 'last_error must match ^[a-z_]{1,64}$'
);
select throws_ok(
  $$ update public.jobs set type = 'send_email' where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '23514', null, 'type is extract_document'
);

-- ===== jobs, as po_worker (org A) =====
update public.jobs set status = 'running'
where id in ('feed0000-0000-4000-8000-0000000b0704', 'feed0000-0000-4000-8000-0000000b0705',
             'feed0000-0000-4000-8000-0000000b0707');
set local role po_worker;
select lives_ok(
  $$ update public.jobs set status = 'queued', last_error = 'llm_timeout' where id = 'feed0000-0000-4000-8000-0000000b0704' $$,
  'po_worker: job running -> queued (transient)'
);
select throws_ok(
  $$ update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b0704' $$,
  '23514', 'status transition not allowed', 'po_worker: job queued -> running is refused (claim_job only)'
);
reset role;
update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b0704';
set local role po_worker;
select lives_ok(
  $$ update public.jobs set status = 'succeeded', last_error = null where id = 'feed0000-0000-4000-8000-0000000b0704' $$,
  'po_worker: job running -> succeeded'
);
select lives_ok(
  $$ update public.jobs set status = 'failed', last_error = 'llm_refusal' where id = 'feed0000-0000-4000-8000-0000000b0705' $$,
  'po_worker: job running -> failed'
);
select throws_ok(
  $$ update public.jobs set status = 'failed', last_error = 'lease_expired' where id = 'feed0000-0000-4000-8000-0000000b0707' $$,
  '42501', 'status change not allowed for this role', 'po_worker: job -> failed with lease_expired is refused'
);
select throws_ok(
  $$ update public.jobs set last_error = 'lease_expired' where id = 'feed0000-0000-4000-8000-0000000b0707' $$,
  '42501', 'status change not allowed for this role', 'po_worker: last_error lease_expired is refused without a status change (Q-PR10-9)'
);
select lives_ok(
  $$ update public.jobs set run_after = now() where id = 'feed0000-0000-4000-8000-0000000b0707' $$,
  'po_worker: a column other than status/last_error passes the guard (attempts: 17, M1 PR 12)'
);
select throws_ok(
  $$ update public.jobs set last_error = 'upload_mismatch' where id = 'feed0000-0000-4000-8000-0000000b0707' $$,
  '42501', 'status change not allowed for this role', 'po_worker: last_error upload_mismatch is refused'
);
reset role;

-- ===== insert guards =====
select throws_ok(
  $$ insert into public.documents (org_id, storage_path, mime, sha256, size_bytes, original_filename, status)
     values ('feed0000-0000-4000-8000-0000000007a0', 'x', 'application/pdf', repeat('c', 64), 1, 'x.pdf', 'received') $$,
  '23514', 'invalid initial state', 'a document must start awaiting_upload'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id, status)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070014', 'running') $$,
  '23514', 'invalid initial state', 'a job must start queued'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id, attempts)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070014', 1) $$,
  '23514', 'invalid initial state', 'a job must start with 0 attempts'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id, lock_token)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070014', gen_random_uuid()) $$,
  '23514', 'invalid initial state', 'a job must start without a lock token'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id, locked_by, locked_at)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070014', 'worker-1', now()) $$,
  '23514', 'invalid initial state', 'a job must start unlocked'
);
set local role po_worker;
select throws_ok(
  $$ select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d070099', 'feed0000-0000-4000-8000-0000000007a0', 99, null) $$,
  '42501', 'permission denied for table documents', 'po_worker cannot insert a document (no INSERT grant; the guard backs it up)'
);
select throws_ok(
  $$ insert into public.jobs (org_id, document_id)
     values ('feed0000-0000-4000-8000-0000000007a0', 'feed0000-0000-4000-8000-00000d070014') $$,
  '42501', 'permission denied for table jobs', 'po_worker cannot insert a job (no INSERT grant; the guard backs it up)'
);
reset role;

-- ===== the guards don't depend on grants: a client with a temporary UPDATE grant =====
grant update on public.documents, public.jobs to authenticated;
grant select on public.jobs to authenticated;
create policy pgtap_tmp_client on public.documents for update to authenticated using (true) with check (true);
create policy pgtap_tmp_client on public.jobs for all to authenticated using (true) with check (true);
grant insert on public.documents to authenticated;
create policy pgtap_tmp_client_insert on public.documents for insert to authenticated with check (true);
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000701","role":"authenticated"}', true);
select throws_ok(
  $$ update public.documents set status = 'extracting' where id = 'feed0000-0000-4000-8000-00000d070001' $$,
  '42501', 'status change not allowed for this role', 'authenticated with an UPDATE grant still cannot change a document status'
);
select throws_ok(
  $$ update public.documents set status = 'failed', error_code = 'lease_expired' where id = 'feed0000-0000-4000-8000-00000d070001' $$,
  '42501', 'status change not allowed for this role', 'authenticated cannot make even a postgres pair'
);
select throws_ok(
  $$ update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b0703' $$,
  '42501', 'status change not allowed for this role', 'authenticated with an UPDATE grant still cannot change a job status'
);
select throws_ok(
  $$ insert into public.documents (org_id, storage_path, mime, sha256, size_bytes, original_filename)
     values ('feed0000-0000-4000-8000-0000000007a0', 'x', 'application/pdf', repeat('d', 64), 1, 'x.pdf') $$,
  '42501', 'insert not allowed for this role', 'authenticated with an INSERT grant still cannot insert a document'
);
reset role;

-- ===== deleting an org removes the whole chain (NO ACTION child FKs, Q-PR10-12) =====
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-00000d0700c1', 'feed0000-0000-4000-8000-0000000007c0', 1, 'feed0000-0000-4000-8000-000000000701');
update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d0700c1';
insert into public.jobs (id, org_id, document_id) values
  ('feed0000-0000-4000-8000-0000000b07c1', 'feed0000-0000-4000-8000-0000000007c0', 'feed0000-0000-4000-8000-00000d0700c1');
update public.jobs set status = 'running' where id = 'feed0000-0000-4000-8000-0000000b07c1';
-- The worker can't choose an extraction's id (ADR 0013): the call finds it by job.
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000007c0', true);
set local role po_worker;
insert into public.extractions (org_id, document_id, job_id, parse_path) values
  ('feed0000-0000-4000-8000-0000000007c0', 'feed0000-0000-4000-8000-00000d0700c1',
   'feed0000-0000-4000-8000-0000000b07c1',
   'feed0000-0000-4000-8000-0000000007c0/feed0000-0000-4000-8000-00000d0700c1/parse.v1.json');
insert into public.llm_calls (org_id, extraction_id, purpose, attempt, provider, model, prompt_version, outcome, latency_ms, reserve_usd)
select 'feed0000-0000-4000-8000-0000000007c0', e.id, 'extract', 1,
       'anthropic', 'model-x', 'extract_po/v2', 'ok', 10, 0.01
from public.extractions e where e.job_id = 'feed0000-0000-4000-8000-0000000b07c1';
reset role;
select throws_ok(
  $$ delete from public.documents where id = 'feed0000-0000-4000-8000-00000d0700c1' $$,
  '23503', null, 'a document with a job can''t be deleted on its own (billing rows stay)'
);
select lives_ok(
  $$ delete from public.organizations where id = 'feed0000-0000-4000-8000-0000000007c0' $$,
  'deleting the org with a full chain succeeds'
);
select is(
  (select (select count(*) from public.documents where org_id = 'feed0000-0000-4000-8000-0000000007c0')
        + (select count(*) from public.jobs where org_id = 'feed0000-0000-4000-8000-0000000007c0')
        + (select count(*) from public.extractions where org_id = 'feed0000-0000-4000-8000-0000000007c0')
        + (select count(*) from public.llm_calls where org_id = 'feed0000-0000-4000-8000-0000000007c0')),
  0::bigint,
  'and leaves no document, job, extraction or llm_call behind'
);

select * from finish();
rollback;
