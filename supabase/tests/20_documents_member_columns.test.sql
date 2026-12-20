-- Whole-diff sec L-3 (migration 20261220132104, owner decision 2026-12-20; ADR 0014
-- "Member columns on documents"): members select a column list of public.documents, never
-- sha256, storage_path or sender_email. uploaded_by stays readable because both storage
-- policies read it as the uploading user; the upload and read-back cases below prove they
-- still pass under the column grant.
-- Rows are never cleaned up by DELETE (protect_objects_delete): the test rolls back.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(11);

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000002001', 'member2001@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000020a0', 'Member columns A', 'pgtap-member-columns-a');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000020a0', 'feed0000-0000-4000-8000-000000002001', 'reviewer');
-- The member's own pending upload, registered just now (inside the 45-minute window).
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
values ('feed0000-0000-4000-8000-00000d200101', 'feed0000-0000-4000-8000-0000000020a0',
        'feed0000-0000-4000-8000-0000000020a0/feed0000-0000-4000-8000-00000d200101/original',
        'application/pdf', repeat('a', 64), 100, 'po.pdf', 'feed0000-0000-4000-8000-000000002001');

create function pg_temp.pgtap_path()
returns text
language sql
immutable
as $$
  select 'feed0000-0000-4000-8000-0000000020a0/feed0000-0000-4000-8000-00000d200101/original';
$$;

-- ===== the grants =====
select results_eq(
  $$ select a.attname::text collate "default"
     from pg_attribute a
     where a.attrelid = 'public.documents'::regclass and a.attnum > 0 and not a.attisdropped
       and has_column_privilege('authenticated', a.attrelid, a.attnum, 'SELECT')
     order by a.attname $$,
  $$ values ('created_at'), ('error_code'), ('id'), ('mime'), ('org_id'), ('original_filename'),
            ('page_count'), ('received_at'), ('size_bytes'), ('source'), ('status'),
            ('updated_at'), ('uploaded_by') $$,
  'documents: members select exactly the API''s columns and uploaded_by (no sha256, storage_path, sender_email)'
);
select ok(
  not has_table_privilege('authenticated', 'public.documents', 'SELECT')
  and not has_any_column_privilege('anon', 'public.documents', 'SELECT')
  and not has_any_column_privilege('service_role', 'public.documents', 'SELECT')
  and not has_any_column_privilege('po_api', 'public.documents', 'SELECT'),
  'documents: no table-level SELECT for authenticated, and nothing for anon, service_role, po_api'
);

-- ===== as the member =====
set local role authenticated;
select set_config('request.jwt.claims',
  '{"sub": "feed0000-0000-4000-8000-000000002001", "role": "authenticated"}', true);

-- Positive control: the API's query shape (app/services/documents.py) and uploaded_by.
select results_eq(
  $$ select id, status, mime, size_bytes, original_filename, page_count, source, error_code, uploaded_by
     from public.documents d where d.org_id = 'feed0000-0000-4000-8000-0000000020a0' $$,
  $$ values ('feed0000-0000-4000-8000-00000d200101'::uuid, 'awaiting_upload'::text,
             'application/pdf'::text, 100::bigint, 'po.pdf'::text, null::integer, 'upload'::text,
             null::text, 'feed0000-0000-4000-8000-000000002001'::uuid) $$,
  'the member reads their document with the API''s columns and uploaded_by'
);
select throws_ok($$ select sha256 from public.documents $$, '42501', 'permission denied for table documents',
  'documents.sha256: permission denied for a member');
select throws_ok($$ select storage_path from public.documents $$, '42501', 'permission denied for table documents',
  'documents.storage_path: permission denied for a member');
select throws_ok($$ select sender_email from public.documents $$, '42501', 'permission denied for table documents',
  'documents.sender_email: permission denied for a member');
select throws_ok($$ select * from public.documents $$, '42501', 'permission denied for table documents',
  'documents select *: permission denied for a member (PostgREST select=*)');
select throws_ok($$ select id from public.documents where sha256 = repeat('a', 64) $$, '42501', 'permission denied for table documents',
  'documents: a filter on sha256 is refused too (no guessing a file by its hash)');

-- The storage policies read d.uploaded_by / d.updated_at as this user: they still pass.
select lives_ok(
  $$ insert into storage.objects (bucket_id, name, owner_id, metadata)
     values ('documents', pg_temp.pgtap_path(), 'feed0000-0000-4000-8000-000000002001',
             '{"size": 100, "mimetype": "application/pdf"}') $$,
  'documents_insert_own_pending still admits the uploader''s own pending upload'
);
select set_config('storage.operation', 'storage.object.get_authenticated', true);
select is(
  (select count(*) from storage.objects o where o.bucket_id = 'documents' and o.name = pg_temp.pgtap_path()),
  1::bigint,
  'documents_select_own_pending still lets the uploader read their pending object back'
);
reset role;

-- The definer functions are unaffected (they run as postgres): confirm_upload's view of the row.
select is(
  (select sha256 from public.documents where id = 'feed0000-0000-4000-8000-00000d200101'),
  repeat('a', 64),
  'postgres (the definer functions'' owner) still reads sha256'
);

select * from finish();
rollback;
