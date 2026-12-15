-- M1 PR 14: the private `parses` bucket (plan Q-PR14-2 (b), D2a; owner condition
-- 2026-12-15). The parse record is document content: no member, anon or server login can
-- read, sign, list, write, update or delete a `parses` object; only the worker reaches it,
-- through storage-api with SUPABASE_SECRET_KEY (which bypasses RLS; not testable in SQL,
-- covered by the T10 integration test). The API never does (D2a).
-- A planted object sits at the member's own pending document's path in `parses`, i.e.
-- exactly where documents' own policies would match if they forgot their bucket_id check.
-- Rows are never cleaned up by DELETE (protect_objects_delete): the test rolls back.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(33);

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000001901', 'member1901@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000019a0', 'Parses A', 'pgtap-parses-a');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000019a0', 'feed0000-0000-4000-8000-000000001901', 'admin');
-- A pending document of the member (what documents_* policies key on).
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
values ('feed0000-0000-4000-8000-00000d190101', 'feed0000-0000-4000-8000-0000000019a0',
        'feed0000-0000-4000-8000-0000000019a0/feed0000-0000-4000-8000-00000d190101/original',
        'application/pdf', repeat('a', 64), 100, 'po.pdf', 'feed0000-0000-4000-8000-000000001901');

create function pg_temp.pgtap_parse_path()
returns text
language sql
immutable
as $$
  select 'feed0000-0000-4000-8000-0000000019a0/feed0000-0000-4000-8000-00000d190101/parse.v1.json';
$$;
create function pg_temp.pgtap_original_path()
returns text
language sql
immutable
as $$
  select 'feed0000-0000-4000-8000-0000000019a0/feed0000-0000-4000-8000-00000d190101/original';
$$;
-- Planted as postgres (as the worker's storage-api call would leave it), owned by the member.
insert into storage.objects (bucket_id, name, owner_id, metadata) values
  ('parses', pg_temp.pgtap_parse_path(), 'feed0000-0000-4000-8000-000000001901',
   '{"mimetype": "application/json", "size": 10}'),
  ('parses', pg_temp.pgtap_original_path(), 'feed0000-0000-4000-8000-000000001901',
   '{"mimetype": "application/json", "size": 10}'),
  -- The positive control: the same pending original in documents.
  ('documents', pg_temp.pgtap_original_path(), 'feed0000-0000-4000-8000-000000001901',
   '{"mimetype": "application/pdf", "size": 100}');

create function pg_temp.pgtap_reads()
returns bigint
language sql
as $$
  select count(*) from storage.objects o where o.bucket_id = 'parses';
$$;
create function pg_temp.pgtap_op(p_operation text)
returns void
language sql
as $$
  select set_config('storage.operation', p_operation, true);
$$;

-- ===== the bucket row (owner condition: private, with limits) =====
select results_eq(
  $$ select public, file_size_limit, array(select unnest(allowed_mime_types) order by 1)
     from storage.buckets where id = 'parses' $$,
  $$ values (false, 20971520::bigint, array['application/json']) $$,
  'bucket parses: private, 20971520 bytes, application/json only'
);
select is(
  (select public from storage.buckets where id = 'documents'), false,
  'documents is still private'
);
select ok(
  not (select 'application/json' = any (allowed_mime_types) from storage.buckets where id = 'documents'),
  'documents still refuses application/json (its six types unchanged)'
);

-- ===== no policy reaches parses =====
select is_empty(
  $$ select 1 from pg_policies
     where schemaname = 'storage'
       and (coalesce(qual, '') ~* 'parses' or coalesce(with_check, '') ~* 'parses') $$,
  'no storage policy mentions parses'
);
select results_eq(
  $$ select policyname::text collate "C" from pg_policies
     where schemaname = 'storage' and tablename = 'objects' order by 1 $$,
  $$ values ('documents_insert_own_pending'::text collate "C"), ('documents_select_own_pending') $$,
  'storage.objects keeps exactly the two documents policies (PR 10, PR 13)'
);
select ok(
  (select bool_and(coalesce(qual, '') || coalesce(with_check, '') ~ 'bucket_id = ''documents''::text')
   from pg_policies where schemaname = 'storage' and tablename = 'objects'),
  'every storage.objects policy is pinned to bucket documents'
);

-- ===== no server login has a grant on storage.objects (the API never reaches parses) =====
select ok(not has_table_privilege('po_api', 'storage.objects', 'select'), 'po_api: no SELECT on storage.objects');
select ok(not has_table_privilege('po_api', 'storage.objects', 'insert'), 'po_api: no INSERT on storage.objects');
select ok(not has_table_privilege('po_worker', 'storage.objects', 'select'), 'po_worker: no SELECT on storage.objects (its access is storage-api with the secret key)');
select ok(not has_table_privilege('po_worker', 'storage.objects', 'insert'), 'po_worker: no INSERT on storage.objects');

-- ===== as the member, under every storage-api operation =====
set local role authenticated;
select set_config('request.jwt.claims',
  '{"sub":"feed0000-0000-4000-8000-000000001901","role":"authenticated"}', true);

select is(pg_temp.pgtap_reads(), 0::bigint, 'member, plain SQL: reads nothing in parses');
select pg_temp.pgtap_op('storage.object.get_authenticated');
select is(
  (select count(*) from storage.objects o
   where o.bucket_id = 'documents' and o.name = pg_temp.pgtap_original_path()), 1::bigint,
  'control: the member does read their own pending original in documents (PR 13 read-back)'
);
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, get_authenticated: nothing (even at their own pending original path)');
select pg_temp.pgtap_op('storage.object.sign');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, sign: nothing');
select pg_temp.pgtap_op('storage.object.sign_many');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, sign_many: nothing');
select pg_temp.pgtap_op('storage.object.get_signed');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, get_signed: nothing');
select pg_temp.pgtap_op('storage.object.list');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, list: nothing');
select pg_temp.pgtap_op('storage.object.list_v2');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, list_v2: nothing');
select pg_temp.pgtap_op('storage.object.info_authenticated');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, info_authenticated: nothing');
select pg_temp.pgtap_op('storage.object.copy');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, copy: nothing');
select pg_temp.pgtap_op('storage.s3.object.get');
select is(pg_temp.pgtap_reads(), 0::bigint, 'member, s3 get: nothing');
select pg_temp.pgtap_op('storage.object.upload');

select throws_ok(
  $$ insert into storage.objects (bucket_id, name, owner, owner_id, metadata, version)
     values ('parses', 'feed0000-0000-4000-8000-0000000019a0/feed0000-0000-4000-8000-00000d190101/original',
             'feed0000-0000-4000-8000-000000001901', 'feed0000-0000-4000-8000-000000001901',
             '{"mimetype": "application/json", "contentLength": 5}', 'v1') $$,
  '42501', null,
  'member: INSERT into parses at their own pending path is refused'
);
select throws_ok(
  $$ insert into storage.objects (bucket_id, name, owner, owner_id, metadata, version)
     values ('parses', 'feed0000-0000-4000-8000-0000000019a0/feed0000-0000-4000-8000-00000d190101/parse.v2.json',
             'feed0000-0000-4000-8000-000000001901', 'feed0000-0000-4000-8000-000000001901',
             '{"mimetype": "application/json", "contentLength": 5}', 'v1') $$,
  '42501', null,
  'member: INSERT of a new parse record is refused'
);
select pg_temp.pgtap_op('storage.object.update');
select is_empty(
  $$ update storage.objects set metadata = '{}' where bucket_id = 'parses' returning 1 $$,
  'member: UPDATE of a parses object changes nothing'
);
select pg_temp.pgtap_op('storage.object.delete');
-- Storage-api's delete route sets storage.allow_delete_query (protect_delete refuses any
-- SQL DELETE otherwise, before RLS has a say): with it set, RLS alone must refuse.
select set_config('storage.allow_delete_query', 'true', true);
select is_empty(
  $$ delete from storage.objects where bucket_id = 'parses' returning 1 $$,
  'member: DELETE of a parses object changes nothing'
);
select is(
  (select count(*) from storage.buckets where id = 'parses'), 0::bigint,
  'member: cannot even see the parses bucket row'
);

-- ===== as anon =====
reset role;
set local role anon;
select set_config('request.jwt.claims', '{"role":"anon"}', true);
select pg_temp.pgtap_op('storage.object.get_authenticated');
select is(pg_temp.pgtap_reads(), 0::bigint, 'anon, get_authenticated: nothing');
select pg_temp.pgtap_op('storage.object.list');
select is(pg_temp.pgtap_reads(), 0::bigint, 'anon, list: nothing');
select pg_temp.pgtap_op('storage.object.upload');
select throws_ok(
  $$ insert into storage.objects (bucket_id, name, metadata) values ('parses', 'x/y/parse.v1.json', '{}') $$,
  '42501', null,
  'anon: INSERT into parses is refused'
);

-- ===== the planted objects are untouched =====
reset role;
select is(pg_temp.pgtap_reads(), 2::bigint, 'postgres: both planted parses objects are still there');
select is(
  (select metadata::text from storage.objects where bucket_id = 'parses' and name = pg_temp.pgtap_parse_path()),
  '{"size": 10, "mimetype": "application/json"}',
  'the member''s UPDATE attempt left the record unchanged'
);
select is(
  (select count(*) from storage.objects
   where bucket_id = 'documents' and name like 'feed0000-0000-4000-8000-0000000019a0/%'), 1::bigint,
  'documents under this org holds only the control object'
);
select is(
  (select count(*) from storage.buckets where id in ('documents', 'parses')), 2::bigint,
  'exactly the two buckets of M1'
);

select * from finish();
rollback;
