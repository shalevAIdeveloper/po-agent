-- M1 PR 10: the `documents` bucket and its storage.objects policy (ADR 0013 "Storage",
-- OD8, OD20, OD21; plan D5, Q-PR10-1..3). PR 13 adds the read-back SELECT policy
-- documents_select_own_pending (pgTAP 18); here only its place in the inventory and that a
-- plain SQL client (no storage.operation) still reads nothing and still can't upsert. The policy is exercised with the exact INSERT
-- storage-api's createObject runs as the caller (F3), with metadata = {mimetype,
-- contentLength}, the only keys present at check time (F4, probe T9).
-- Rows are never cleaned up by DELETE (protect_objects_delete, F2): the test rolls back.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(39);

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000000901', 'uploader901@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000902', 'reviewer902@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000000903', 'reviewer903@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000009a0', 'Storage A', 'pgtap-storage-a'),
  ('feed0000-0000-4000-8000-0000000009b0', 'Storage B', 'pgtap-storage-b');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000009a0', 'feed0000-0000-4000-8000-000000000901', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000009a0', 'feed0000-0000-4000-8000-000000000902', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000009b0', 'feed0000-0000-4000-8000-000000000903', 'reviewer');
insert into storage.buckets (id, name) values ('pgtap-other', 'pgtap-other');

-- In A: d01-d07 and d09-d14 pending by 901, d08 pending by 902, d02 received by 901;
-- d13 idle 46 minutes, d14 idle 44 minutes (the policy's 45-minute window, sec M-A).
-- In B: d20 pending by 903.
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
select v.id, v.org, v.org::text || '/' || v.id::text || '/original', 'application/pdf',
       lpad(n::text, 64, '0'), 100, 'po.pdf', v.who
from generate_series(1, 20) as n
cross join lateral (
  select ('feed0000-0000-4000-8000-00000d0901' || lpad(n::text, 2, '0'))::uuid as id,
         case when n = 20 then 'feed0000-0000-4000-8000-0000000009b0'::uuid
              else 'feed0000-0000-4000-8000-0000000009a0'::uuid end as org,
         case when n = 8 then 'feed0000-0000-4000-8000-000000000902'::uuid
              when n = 20 then 'feed0000-0000-4000-8000-000000000903'::uuid
              else 'feed0000-0000-4000-8000-000000000901'::uuid end as who
) as v
where n <= 14 or n = 20;
update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d090102';
update public.documents set updated_at = now() - interval '46 minutes' where id = 'feed0000-0000-4000-8000-00000d090113';
update public.documents set updated_at = now() - interval '44 minutes' where id = 'feed0000-0000-4000-8000-00000d090114';

-- The object path of document n, built from constants: a lookup as the caller would hit
-- documents' RLS and give null for a hidden row (a refusal for the wrong reason).
create function pg_temp.pgtap_path(p_n integer)
returns text
language sql
immutable
as $$
  select case when p_n = 20 then 'feed0000-0000-4000-8000-0000000009b0'
              else 'feed0000-0000-4000-8000-0000000009a0' end
         || '/feed0000-0000-4000-8000-00000d0901' || lpad(p_n::text, 2, '0') || '/original';
$$;
-- storage-api's createObject (x-upsert: false): a plain INSERT, no RETURNING (F3).
create function pg_temp.pgtap_put(
  p_name text,
  p_metadata jsonb default '{"mimetype": "application/pdf", "contentLength": 5}',
  p_owner text default 'feed0000-0000-4000-8000-000000000901',
  p_bucket text default 'documents'
)
returns void
language sql
as $$
  insert into storage.objects (bucket_id, name, owner, owner_id, metadata, user_metadata, version)
  values (p_bucket, p_name, p_owner::uuid, p_owner, p_metadata, null, 'v1');
$$;

-- ===== the bucket (ADR 0013; owner: limits on the row itself, Q-PR10-4) =====
select results_eq(
  $$ select public, file_size_limit, array(select unnest(allowed_mime_types) order by 1)
     from storage.buckets where id = 'documents' $$,
  $$ values (false, 20971520::bigint,
             array['application/pdf', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                   'image/jpeg', 'image/png', 'message/rfc822', 'text/csv']) $$,
  'bucket documents: private, 20971520 bytes, the six MIME types'
);

-- ===== the policy inventory on storage.objects (OD8, OD21; PR 13 D1 amends OD21) =====
-- Intended change in PR 13: the read-back SELECT policy joins the INSERT policy.
select results_eq(
  $$ select policyname::text collate "C", cmd::text collate "C", roles::text collate "C",
            qual is null, with_check is null
     from pg_policies where schemaname = 'storage' and tablename = 'objects'
     order by policyname collate "C" $$,
  $$ values ('documents_insert_own_pending'::text collate "C", 'INSERT'::text collate "C",
             '{authenticated}'::text collate "C", true, false),
            ('documents_select_own_pending', 'SELECT', '{authenticated}', false, true) $$,
  'storage.objects: exactly two policies, INSERT and the PR 13 read-back SELECT, both for authenticated (no UPDATE or DELETE)'
);
select is_empty(
  $$ select 1 from pg_policies
     where schemaname = 'storage' and ('anon' = any (roles) or 'public' = any (roles)) $$,
  'no storage policy for anon or public'
);
-- The `::uuid` casts sit only in the THEN branch of `CASE WHEN (name ~ <regex>)`: AND
-- doesn't fix the evaluation order, so a bare `regex AND exists(... ::uuid ...)` could
-- raise 22P02 instead of refusing (plan D5; qa M16).
select ok(
  (select strpos(w, 'CASE') between 1 and strpos(w, 'WHEN (name ~ ''^[0-9a-f]{8}-[0-9a-f]{4}-') - 1
          and strpos(w, 'WHEN (name ~ ''^[0-9a-f]{8}-[0-9a-f]{4}-') < strpos(w, 'THEN (EXISTS')
          and strpos(w, 'THEN (EXISTS') < strpos(w, '::uuid')
   from (select with_check as w from pg_policies
         where schemaname = 'storage' and policyname = 'documents_insert_own_pending') as p),
  'the policy casts path segments to uuid only inside CASE WHEN (name ~ <path regex>) THEN'
);
select is_empty(
  $$ select 1 from pg_policies where schemaname = 'storage' and tablename = 'buckets' $$,
  'no policy on storage.buckets: clients can neither list nor change buckets'
);

-- ===== as the uploader (901) =====
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000901","role":"authenticated"}', true);

select lives_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(1)) $$,
  'the uploader''s own pending path, {mimetype, contentLength}: allowed'
);
select lives_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(4), '{"mimetype": "application/pdf"}') $$,
  'no contentLength: allowed (null-tolerant)'
);
select lives_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(5), '{"contentLength": 5}') $$,
  'no mimetype: allowed (null-tolerant)'
);
select lives_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(6), '{"size": 20971520, "mimetype": "text/csv", "contentLength": 20971520}') $$,
  'size and contentLength at the cap: allowed'
);
select lives_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(7), null) $$,
  'no metadata at all: allowed (the bucket and confirm_upload still check)'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(1)) $$,
  '23505', null, 'a second plain upload to the same path: already exists (T5)'
);

-- the row must have been registered or resumed in the last 45 minutes: a signed upload
-- URL lives 2 h and skips RLS on upload, so 45 min + 2 h narrows the gap to the 3 h
-- takeover age (sec M-A); a transfer started before the token expired can still finish
-- after a takeover (residual, M1-ORPHANS; L-2)
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(13)) $$,
  '42501', null, 'the own pending path is refused once the row is idle over 45 minutes'
);
select lives_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(14)) $$,
  'the own pending path is allowed while the row is idle under 45 minutes'
);

-- path and row
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(8)) $$,
  '42501', null, 'another member''s pending path is refused (sec N1)'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(20)) $$,
  '42501', null, 'a pending path in org B is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(2)) $$,
  '42501', null, 'a received document''s path is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put('not-a-uuid/' || split_part(pg_temp.pgtap_path(9), '/', 2) || '/original') $$,
  '42501', null, 'a non-uuid segment is refused by the regex (42501, not a 22P02 cast error)'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), p_bucket => 'pgtap-other') $$,
  '42501', null, 'the right path in another bucket is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(upper(pg_temp.pgtap_path(9))) $$,
  '42501', null, 'an upper-case uuid path is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(replace(pg_temp.pgtap_path(9), '/original', '/parse.v1.json')) $$,
  '42501', null, 'the parse path is refused (worker only)'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9) || '/x') $$,
  '42501', null, 'an extra trailing segment is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put('x/' || pg_temp.pgtap_path(9)) $$,
  '42501', null, 'an extra leading segment is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), p_owner => 'feed0000-0000-4000-8000-000000000902') $$,
  '42501', null, 'owner_id other than the caller is refused (Q-PR10-3)'
);

-- size and type (Q-PR10-1: both keys, null-tolerant; Q-PR10-2: bound only)
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), '{"mimetype": "application/pdf", "contentLength": 20971521}') $$,
  '42501', null, 'contentLength over 20971520 is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), '{"mimetype": "application/pdf", "contentLength": -5}') $$,
  '42501', null, 'a negative contentLength is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), '{"mimetype": "application/pdf", "contentLength": "5abc"}') $$,
  '42501', null, 'a non-numeric contentLength is refused (42501, not a cast error)'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), '{"mimetype": "application/pdf", "contentLength": "1e3"}') $$,
  '42501', null, 'a contentLength in exponent form is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), '{"mimetype": "text/html", "contentLength": 5}') $$,
  '42501', null, 'a mimetype outside the six is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), '{"size": 20971521, "mimetype": "application/pdf"}') $$,
  '42501', null, 'size over 20971520 is refused'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(9), '{"size": "big", "mimetype": "application/pdf"}') $$,
  '42501', null, 'a non-numeric size is refused'
);

-- upserts need SELECT and UPDATE: there is no UPDATE policy, and the SELECT policy passes
-- only storage-api's authenticated GET and info (F3, T6/T7; pgTAP 18; 16b). The conflict
-- target is storage-api v1.112.1's (dist/storage/database/pg.js, after the
-- objects-current-version-index migration); v1.72.1 used (name, bucket_id), which no
-- longer matches a unique index (42P10, not the policy's 42501).
select throws_ok(
  $$ insert into storage.objects (bucket_id, name, owner, owner_id, metadata, version)
     values ('documents', pg_temp.pgtap_path(1), 'feed0000-0000-4000-8000-000000000901',
             'feed0000-0000-4000-8000-000000000901', '{"mimetype": "application/pdf", "contentLength": 5}', 'v2')
     on conflict (bucket_id, name collate "C") where archived_at is null
     do update set metadata = excluded.metadata, version = excluded.version
     returning * $$,
  '42501', null, 'an upsert onto the existing object is refused'
);
select throws_ok(
  $$ insert into storage.objects (bucket_id, name, owner, owner_id, metadata, version)
     values ('documents', pg_temp.pgtap_path(10), 'feed0000-0000-4000-8000-000000000901',
             'feed0000-0000-4000-8000-000000000901', '{"mimetype": "application/pdf", "contentLength": 5}', 'v1')
     on conflict (bucket_id, name collate "C") where archived_at is null
     do update set metadata = excluded.metadata
     returning * $$,
  '42501', null, 'an upsert to a new path is refused too (RETURNING needs SELECT)'
);

-- no read, change or delete
select is_empty(
  $$ select 1 from storage.objects $$,
  'the uploader reads no object, not even their own (no storage.operation: the SELECT policy is false)'
);

-- ===== the other member (902) and org B's member (903) =====
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000902","role":"authenticated"}', true);
select lives_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(8), p_owner => 'feed0000-0000-4000-8000-000000000902') $$,
  'the other member uploads to their own pending path'
);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(11), p_owner => 'feed0000-0000-4000-8000-000000000902') $$,
  '42501', null, 'the other member cannot upload into the first member''s pending path (sec N1)'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000903","role":"authenticated"}', true);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(11), p_owner => 'feed0000-0000-4000-8000-000000000903') $$,
  '42501', null, 'org B''s member cannot upload into org A''s prefix'
);
reset role;

-- ===== the policy's own uploaded_by clause, independent of documents' RLS =====
-- documents' SELECT policy already hides another member's pending row from the EXISTS.
-- Widen it for this test (a temporary extra permissive policy, rolled back) so the
-- storage policy's `uploaded_by = auth.uid()` is the only guard left (sec N1, mutation 13).
create policy pgtap_tmp_members_see_pending on public.documents
  for select to authenticated using (org_id in (select private.user_org_ids()));
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000000902","role":"authenticated"}', true);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(11), p_owner => 'feed0000-0000-4000-8000-000000000902') $$,
  '42501', null, 'even when the pending row is visible, another member cannot upload into it'
);
reset role;

-- ===== anon =====
set local role anon;
select set_config('request.jwt.claims', '{"role":"anon"}', true);
select throws_ok(
  $$ select pg_temp.pgtap_put(pg_temp.pgtap_path(12), p_owner => null) $$,
  '42501', null, 'anon cannot upload'
);
reset role;

select results_eq(
  $$ select count(*) from storage.objects where bucket_id = 'documents' $$,
  $$ values (7::bigint) $$,
  'exactly the seven allowed uploads were stored'
);

select * from finish();
rollback;
