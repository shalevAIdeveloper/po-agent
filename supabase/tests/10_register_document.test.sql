-- M1 PR 10: private.register_document (ADR 0014, OD20): caller checks, inputs, duplicates
-- before the cap, the takeover rule, the daily cap at the UTC-midnight boundary, the
-- org-row lock. Fixed P0xxx codes and messages only.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
-- The daily cap must use UTC midnight whatever the session time zone (UTC+14 here: qa M04).
set local timezone = 'Pacific/Kiritimati';
create extension if not exists pgtap with schema extensions;
-- Only to observe the org-row lock mode below; rolled back with the test.
create extension if not exists pgrowlocks with schema extensions;

select plan(53);

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000001001', 'owner1001@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001002', 'admin1002@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001003', 'reviewer1003@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001004', 'reviewer1004@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001005', 'reviewer1005@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001006', 'nobody1006@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000010a0', 'Register A', 'pgtap-register-a'),
  ('feed0000-0000-4000-8000-0000000010b0', 'Register B', 'pgtap-register-b'),
  ('feed0000-0000-4000-8000-0000000010c0', 'Register Cap', 'pgtap-register-cap'),
  ('feed0000-0000-4000-8000-0000000010d0', 'Register Before Midnight', 'pgtap-register-before'),
  ('feed0000-0000-4000-8000-0000000010e0', 'Register At Midnight', 'pgtap-register-at'),
  ('feed0000-0000-4000-8000-0000000010f0', 'Register Ceiling', 'pgtap-register-ceiling');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000010a0', 'feed0000-0000-4000-8000-000000001001', 'owner'),
  ('feed0000-0000-4000-8000-0000000010a0', 'feed0000-0000-4000-8000-000000001002', 'admin'),
  ('feed0000-0000-4000-8000-0000000010a0', 'feed0000-0000-4000-8000-000000001003', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000010a0', 'feed0000-0000-4000-8000-000000001004', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000010b0', 'feed0000-0000-4000-8000-000000001005', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000010c0', 'feed0000-0000-4000-8000-000000001001', 'owner'),
  ('feed0000-0000-4000-8000-0000000010d0', 'feed0000-0000-4000-8000-000000001001', 'owner'),
  ('feed0000-0000-4000-8000-0000000010e0', 'feed0000-0000-4000-8000-000000001001', 'owner'),
  ('feed0000-0000-4000-8000-0000000010f0', 'feed0000-0000-4000-8000-000000001001', 'owner');

-- The bucket exists from the storage migration on; create it here only if missing, so a
-- storage.objects fixture row (T14) can stand for an uploaded object.
insert into storage.buckets (id, name) values ('documents', 'documents') on conflict (id) do nothing;

-- Calls register_document as the given user (null: no sub claim).
create function pg_temp.pgtap_as(p_user uuid, p_anonymous boolean default false)
returns void
language sql
as $$
  select set_config(
    'request.jwt.claims',
    case when p_user is null then '{"role":"authenticated"}'
         else pg_catalog.json_build_object('sub', p_user, 'role', 'authenticated',
                                           'is_anonymous', p_anonymous)::text end,
    true);
$$;
-- Valid arguments: a lpad-ed number as the SHA-256.
create function pg_temp.pgtap_register(p_org uuid, p_sha integer, p_limit integer default 200)
returns table (document_id uuid, duplicate boolean, status text, error_code text)
language sql
as $$
  select * from private.register_document(p_org, lpad(p_sha::text, 64, '0'), 'application/pdf', 100, 'po.pdf', p_limit);
$$;

set local role authenticated;

-- ===== caller (P0403, checked before the inputs) =====
select pg_temp.pgtap_as(null);
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  'P0403', 'not authorized', 'no sub claim is refused'
);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001003', true);
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  'P0403', 'not authorized', 'an anonymous member is refused'
);
-- sec L2: auth.uid() also reads the legacy request.jwt.claim.sub; the uid must come from
-- the claims, and both must name the same user.
select set_config('request.jwt.claims', '', true);
select set_config('request.jwt.claim.sub', 'feed0000-0000-4000-8000-000000001003', true);
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  'P0403', 'not authorized', 'a member named only by the legacy request.jwt.claim.sub is refused'
);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001004');
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  'P0403', 'not authorized', 'claims.sub and the legacy claim.sub naming two different members is refused'
);
select set_config('request.jwt.claim.sub', '', true);
-- sec L-A: auth.jwt() prefers the singular legacy request.jwt.claim; the functions read
-- request.jwt.claims only.
select set_config('request.jwt.claims', '', true);
select set_config('request.jwt.claim', '{"sub":"feed0000-0000-4000-8000-000000001003","role":"authenticated"}', true);
select set_config('request.jwt.claim.sub', 'feed0000-0000-4000-8000-000000001003', true);
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  'P0403', 'not authorized', 'a member named only by the legacy request.jwt.claim and claim.sub is refused'
);
select set_config('request.jwt.claim', '', true);
select set_config('request.jwt.claim.sub', '', true);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001006');
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  'P0403', 'not authorized', 'a non-member is refused'
);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001003');
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010ff', 1) $$,
  'P0403', 'not authorized', 'a nonexistent org gets the identical error'
);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001006');
select throws_ok(
  $$ select * from private.register_document('feed0000-0000-4000-8000-0000000010a0', 'nope', 'text/html', 0, '', 0) $$,
  'P0403', 'not authorized', 'a non-member with invalid input gets P0403, not P0400 (order)'
);

-- ===== inputs (P0400 invalid input; one fixed message, no value echoed) =====
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001003');
create function pg_temp.pgtap_bad(p_sha text, p_mime text, p_size bigint, p_name text, p_limit integer)
returns setof record
language sql
as $$
  select * from private.register_document('feed0000-0000-4000-8000-0000000010a0', p_sha, p_mime, p_size, p_name, p_limit);
$$;
select throws_ok($$ select pg_temp.pgtap_bad(repeat('A', 64), 'application/pdf', 100, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'an upper-case sha256 is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 63), 'application/pdf', 100, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'a 63-character sha256 is refused');
select throws_ok($$ select pg_temp.pgtap_bad(null, 'application/pdf', 100, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'a null sha256 is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'text/html', 100, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'a MIME outside the six is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), null, 100, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'a null MIME is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'application/pdf', 0, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'size 0 is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'application/pdf', 20971521, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'size 20971521 is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'application/pdf', 100, '', 200) $$,
  'P0400', 'invalid input', 'an empty filename is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'application/pdf', 100, repeat('x', 256), 200) $$,
  'P0400', 'invalid input', 'a 256-character filename is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'application/pdf', 100, 'a' || chr(10) || 'b.pdf', 200) $$,
  'P0400', 'invalid input', 'a filename with a newline is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'application/pdf', 100, 'po.pdf', null) $$,
  'P0400', 'invalid input', 'a null daily limit is refused');
select throws_ok($$ select pg_temp.pgtap_bad(repeat('a', 64), 'application/pdf', 100, 'po.pdf', 0) $$,
  'P0400', 'invalid input', 'a daily limit of 0 is refused');
select results_eq(
  $$ select duplicate, status, error_code
     from private.register_document('feed0000-0000-4000-8000-0000000010a0', repeat('e', 64),
       'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 20971520, repeat('x', 255), 1000) $$,
  $$ values (false, 'awaiting_upload'::text, null::text) $$,
  'the upper bounds themselves pass (20971520 bytes, 255 characters)'
);

-- ===== success =====
select results_eq(
  $$ select duplicate, status, error_code from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  $$ values (false, 'awaiting_upload'::text, null::text) $$,
  'a new file: a new awaiting_upload document, not a duplicate'
);
reset role;
select results_eq(
  $$ select status, storage_path = org_id::text || '/' || id::text || '/original', uploaded_by,
            mime, size_bytes, original_filename, source, error_code
     from public.documents where sha256 = lpad('1', 64, '0') $$,
  $$ values ('awaiting_upload'::text, true, 'feed0000-0000-4000-8000-000000001003'::uuid,
             'application/pdf'::text, 100::bigint, 'po.pdf'::text, 'upload'::text, null::text) $$,
  'the row: awaiting_upload, storage_path <org>/<id>/original, uploaded_by the caller'
);
select is_empty(
  $$ select 1 from public.jobs j join public.documents d on d.id = j.document_id
     where d.org_id = 'feed0000-0000-4000-8000-0000000010a0' $$,
  'no job yet (confirm_upload creates it)'
);

-- Fixture documents straight from postgres (as register_document would insert them).
create function pg_temp.pgtap_doc(p_org uuid, p_sha integer, p_by uuid)
returns uuid
language sql
as $$
  insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
  select v.id, p_org, p_org::text || '/' || v.id::text || '/original', 'application/pdf',
         lpad(p_sha::text, 64, '0'), 100, 'po.pdf', p_by
  from (select gen_random_uuid() as id) v
  returning id;
$$;
-- Ages a pending upload: only updated_at, which the takeover rule reads (Q-PR10-8), so a
-- rule that read created_at instead fails these tests (qa M03).
create function pg_temp.pgtap_age(p_org uuid, p_sha integer, p_age interval default '4 hours')
returns void
language sql
as $$
  update public.documents set updated_at = now() - p_age
  where org_id = p_org and sha256 = lpad(p_sha::text, 64, '0');
$$;

-- ===== an own resume refreshes updated_at (sec M-A) =====
-- sha 9: the caller's own pending upload, idle 1 hour, so outside the storage policy's
-- 45-minute window until a resume refreshes it.
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 9, 'feed0000-0000-4000-8000-000000001003');
select pg_temp.pgtap_age('feed0000-0000-4000-8000-0000000010a0', 9, interval '1 hour');
-- storage-api's createObject INSERT for the caller's own pending row (as in 09).
-- Members can't select storage_path or sha256 (20261220132104, pgTAP 20), so the row is
-- looked up as postgres (the caller can see it anyway: their own pending row); the INSERT
-- itself still runs as the caller, under the storage policy.
create function pg_temp.pgtap_own_row(p_sha integer)
returns table (path text, uploader uuid)
language sql
security definer
as $$
  select d.storage_path, d.uploaded_by
  from public.documents d
  where d.org_id = 'feed0000-0000-4000-8000-0000000010a0' and d.sha256 = lpad(p_sha::text, 64, '0');
$$;
create function pg_temp.pgtap_put_own(p_sha integer)
returns void
language sql
as $$
  insert into storage.objects (bucket_id, name, owner, owner_id, metadata, version)
  select 'documents', r.path, r.uploader, r.uploader::text,
         '{"mimetype": "application/pdf", "contentLength": 100}', 'v1'
  from pg_temp.pgtap_own_row(p_sha) r;
$$;
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001003');
-- The policy's refusal, by message: a "permission denied" (also 42501) must not pass here.
select throws_ok(
  $$ select pg_temp.pgtap_put_own(9) $$,
  '42501', 'new row violates row-level security policy for table "objects"',
  'an own pending row idle 1 hour can''t take an upload (45-minute window)'
);
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 9) $$,
  $$ values (false, 'awaiting_upload'::text) $$,
  'own resume of the idle row: duplicate = false'
);
reset role;
select is(
  (select updated_at = now() from public.documents
   where org_id = 'feed0000-0000-4000-8000-0000000010a0' and sha256 = lpad('9', 64, '0')),
  true,
  'the own resume refreshed updated_at'
);
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001003');
select lives_ok(
  $$ select pg_temp.pgtap_put_own(9) $$,
  'after the resume the upload passes the storage policy'
);
reset role;
select is(
  (select count(*) from storage.objects o join public.documents d on d.storage_path = o.name
   where o.bucket_id = 'documents' and d.org_id = 'feed0000-0000-4000-8000-0000000010a0'
     and d.sha256 = lpad('9', 64, '0')),
  1::bigint,
  'and the object was stored'
);

-- ===== duplicates, before the cap (Q10, OD19) =====
-- Members can't select sha256 (20261220132104, pgTAP 20): look the document up as postgres.
create temp table pgtap_doc_1 as
  select id from public.documents
  where org_id = 'feed0000-0000-4000-8000-0000000010a0' and sha256 = lpad('1', 64, '0');
grant select on pgtap_doc_1 to authenticated;
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001003');
select results_eq(
  $$ select document_id, duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  $$ select id, false, 'awaiting_upload'::text from pgtap_doc_1 $$,
  'own pending upload: the same document, duplicate = false (resume)'
);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001004');
select results_eq(
  $$ select duplicate, status, error_code from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  $$ values (true, 'awaiting_upload'::text, null::text) $$,
  'another member''s fresh pending upload: duplicate, awaiting_upload (409 upload in progress)'
);
reset role;
select pg_temp.pgtap_age('feed0000-0000-4000-8000-0000000010a0', 1);
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001004');
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  $$ values (false, 'awaiting_upload'::text) $$,
  'another member''s pending upload over 3 hours old with no object: taken over, duplicate = false'
);
reset role;
select is(
  (select uploaded_by from public.documents where org_id = 'feed0000-0000-4000-8000-0000000010a0' and sha256 = lpad('1', 64, '0')),
  'feed0000-0000-4000-8000-000000001004'::uuid,
  'the takeover makes the caller the uploader'
);
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001002');
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 1) $$,
  $$ values (true, 'awaiting_upload'::text) $$,
  'right after a takeover a third member is refused: the 3 hours restart (Q-PR10-8)'
);
reset role;

-- sha 2: old, with the first member's object already stored; sha 3: old, uploader deleted;
-- sha 4: failed upload_mismatch; sha 5: received.
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 2, 'feed0000-0000-4000-8000-000000001003');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 3, null);
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 4, 'feed0000-0000-4000-8000-000000001003');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 5, 'feed0000-0000-4000-8000-000000001003');
select pg_temp.pgtap_age('feed0000-0000-4000-8000-0000000010a0', 2);
select pg_temp.pgtap_age('feed0000-0000-4000-8000-0000000010a0', 3);
-- The 3-hour boundary (sec M1): sha 6 exactly 3 h idle, sha 7 one second short, sha 8
-- with a deleted uploader but only 2 h idle.
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 6, 'feed0000-0000-4000-8000-000000001003');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 7, 'feed0000-0000-4000-8000-000000001003');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010a0', 8, null);
select pg_temp.pgtap_age('feed0000-0000-4000-8000-0000000010a0', 6, interval '3 hours');
select pg_temp.pgtap_age('feed0000-0000-4000-8000-0000000010a0', 7, interval '3 hours' - interval '1 second');
select pg_temp.pgtap_age('feed0000-0000-4000-8000-0000000010a0', 8, interval '2 hours');
update public.documents set status = 'failed', error_code = 'upload_mismatch'
where org_id = 'feed0000-0000-4000-8000-0000000010a0' and sha256 = lpad('4', 64, '0');
update public.documents set status = 'received'
where org_id = 'feed0000-0000-4000-8000-0000000010a0' and sha256 = lpad('5', 64, '0');
insert into storage.objects (bucket_id, name, owner_id, metadata)
select 'documents', d.storage_path, d.uploaded_by::text, '{"size": 100, "mimetype": "application/pdf"}'
from public.documents d
where d.org_id = 'feed0000-0000-4000-8000-0000000010a0' and d.sha256 = lpad('2', 64, '0');

set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001004');
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 2) $$,
  $$ values (true, 'awaiting_upload'::text) $$,
  'an old pending upload whose object exists is not taken over (409)'
);
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 3) $$,
  $$ values (false, 'awaiting_upload'::text) $$,
  'an old pending upload whose uploader was deleted (null) is taken over'
);
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 6) $$,
  $$ values (false, 'awaiting_upload'::text) $$,
  'exactly 3 hours idle: taken over (the boundary counts as old)'
);
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 7) $$,
  $$ values (true, 'awaiting_upload'::text) $$,
  'one second under 3 hours idle: not taken over (409)'
);
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 8) $$,
  $$ values (true, 'awaiting_upload'::text) $$,
  'a deleted uploader''s pending upload under 3 hours idle: duplicate (409), not taken over'
);
select results_eq(
  $$ select duplicate, status, error_code from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 4) $$,
  $$ values (true, 'failed'::text, 'upload_mismatch'::text) $$,
  'a failed document: duplicate with its status and error_code'
);
select results_eq(
  $$ select duplicate, status, error_code from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a0', 5) $$,
  $$ values (true, 'received'::text, null::text) $$,
  'a received document: duplicate with its status'
);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001005');
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010b0', 1) $$,
  $$ values (false, 'awaiting_upload'::text) $$,
  'the same file in another org is a new document (Q10)'
);
reset role;
select results_eq(
  $$ select uploaded_by from public.documents
     where org_id = 'feed0000-0000-4000-8000-0000000010a0' and sha256 in (lpad('2', 64, '0'), lpad('3', 64, '0'))
     order by sha256 $$,
  $$ values ('feed0000-0000-4000-8000-000000001003'::uuid), ('feed0000-0000-4000-8000-000000001004'::uuid) $$,
  'the uploader is unchanged where an object exists, and the caller where it was taken over'
);
select is(
  (select count(*) from public.documents where sha256 = lpad('1', 64, '0')
     and org_id in ('feed0000-0000-4000-8000-0000000010a0', 'feed0000-0000-4000-8000-0000000010b0')),
  2::bigint,
  'one row per org for the same file'
);

-- ===== daily cap (Q11, OD14): every status counts, awaiting_upload included =====
-- Org Cap: 2 pending documents today, limit 3.
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010c0', 101, 'feed0000-0000-4000-8000-000000001001');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010c0', 102, 'feed0000-0000-4000-8000-000000001001');
-- Before Midnight: one document at UTC midnight - 1 s; At Midnight: one at UTC midnight.
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010d0', 201, 'feed0000-0000-4000-8000-000000001001');
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010e0', 301, 'feed0000-0000-4000-8000-000000001001');
update public.documents
set created_at = (date_trunc('day', now() at time zone 'utc') at time zone 'utc') - interval '1 second'
where org_id = 'feed0000-0000-4000-8000-0000000010d0';
update public.documents
set created_at = (date_trunc('day', now() at time zone 'utc') at time zone 'utc')
where org_id = 'feed0000-0000-4000-8000-0000000010e0';
-- Ceiling: 999 documents today.
select pg_temp.pgtap_doc('feed0000-0000-4000-8000-0000000010f0', 1000 + n, 'feed0000-0000-4000-8000-000000001001')
from generate_series(1, 999) as n;

set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001001');
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010c0', 103, 3) $$,
  $$ values (false, 'awaiting_upload'::text) $$,
  'limit - 1 documents today: the next one passes'
);
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010c0', 104, 3) $$,
  'P0429', 'daily limit reached', 'limit documents today (all awaiting_upload): refused'
);
select results_eq(
  $$ select duplicate, status from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010c0', 101, 3) $$,
  $$ values (false, 'awaiting_upload'::text) $$,
  'a duplicate is still answered over the cap (duplicate first)'
);
select results_eq(
  $$ select duplicate from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010d0', 202, 1) $$,
  $$ values (false) $$,
  'a document at UTC midnight - 1 s does not count today'
);
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010e0', 302, 1) $$,
  'P0429', 'daily limit reached', 'a document at UTC midnight counts today'
);
select results_eq(
  $$ select duplicate from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010f0', 3000, 5000) $$,
  $$ values (false) $$,
  'limit 5000 with 999 today: the 1000th passes'
);
select throws_ok(
  $$ select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010f0', 3001, 5000) $$,
  'P0429', 'daily limit reached', 'limit 5000 is clamped to 1000 (sec L9)'
);
reset role;

-- ===== the org row is locked FOR NO KEY UPDATE by the call (ADR 0003 lock order) =====
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000010a9', 'Register Lock', 'pgtap-register-lock');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000010a9', 'feed0000-0000-4000-8000-000000001001', 'owner');
create function pg_temp.pgtap_org_lock_modes()
returns text[]
language sql
as $$
  select coalesce((select l.modes from extensions.pgrowlocks('public.organizations') l
                   join public.organizations o on o.ctid = l.locked_row
                   where o.id = 'feed0000-0000-4000-8000-0000000010a9'), '{}');
$$;
select ok(
  not ('For No Key Update' = any (pg_temp.pgtap_org_lock_modes())),
  'before the call the org row is not locked for no key update'
);
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001001');
select * from pg_temp.pgtap_register('feed0000-0000-4000-8000-0000000010a9', 1);
reset role;
select ok(
  'For No Key Update' = any (pg_temp.pgtap_org_lock_modes()),
  'after the call this transaction holds the org row FOR NO KEY UPDATE'
);

select * from finish();
rollback;
