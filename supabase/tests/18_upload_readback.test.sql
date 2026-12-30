-- M1 PR 13 (plan D1, Q-PR13-1/2 (a); owner 2026-12-14, R2): the read-back of the uploader's
-- own pending object and confirm_upload's SHA-256 check.
--   1. Storage SELECT policy documents_select_own_pending: only the uploader, only their own
--      object, only while its document is awaiting_upload, and only for storage-api's direct
--      authenticated GET and, since 20261229140006 (16b, Smart CDN), its authenticated info
--      (`object.get_authenticated_info`, the request the hosted CDN sends first), each with
--      or without a `storage.` prefix: signing, listing, HEAD on /object/authenticated,
--      copy and upsert are refused, so no signed download URL can be minted (HEAD on the
--      info URLs carries the info operation: headers only; integration test). Operation names are storage-api v1.112.1's
--      (dist/http/routes/operations.js), the hosted version (16b).
--   2. private.confirm_upload(uuid, uuid, text): p_object_sha256 must be 64 lower-case hex
--      (else P0400); a hash differing from documents.sha256 ends failed / upload_mismatch with
--      no job, after the existing P0409 and size/type checks. The 2-arg signature is gone.
-- Objects are fixture rows inserted as postgres (T14); the test rolls back.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(71);

-- U (1801) uploader and V (1802) reviewer in org A; W (1803) reviewer in org B.
insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000001801', 'uploader1801@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001802', 'reviewer1802@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001803', 'reviewer1803@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000018a0', 'Readback A', 'pgtap-readback-a'),
  ('feed0000-0000-4000-8000-0000000018b0', 'Readback B', 'pgtap-readback-b');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000018a0', 'feed0000-0000-4000-8000-000000001801', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000018a0', 'feed0000-0000-4000-8000-000000001802', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000018b0', 'feed0000-0000-4000-8000-000000001803', 'reviewer');

-- The bucket exists from the storage migration on; created here only if missing (T14).
insert into storage.buckets (id, name) values ('documents', 'documents') on conflict (id) do nothing;
insert into storage.buckets (id, name) values ('pgtap-other', 'pgtap-other');

-- Pending PDFs of 100 bytes in A, uploaded by U, sha256 = lpad(n, 64, '0'):
--   d01-d04 the read policy (d02 later received, d03 later failed, d04 later taken over by V);
--   d10-d16 confirm_upload.
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
select v.id, 'feed0000-0000-4000-8000-0000000018a0',
       'feed0000-0000-4000-8000-0000000018a0/' || v.id::text || '/original',
       'application/pdf', lpad(n::text, 64, '0'), 100, 'po.pdf', 'feed0000-0000-4000-8000-000000001801'
from generate_series(1, 16) as n
cross join lateral (select ('feed0000-0000-4000-8000-00000d1801' || lpad(n::text, 2, '0'))::uuid as id) as v
where n <= 4 or n >= 10;

-- The object path of document n, built from constants (a lookup as the caller would hit
-- documents' RLS).
create function pg_temp.pgtap_path(p_n integer)
returns text
language sql
immutable
as $$
  select 'feed0000-0000-4000-8000-0000000018a0/feed0000-0000-4000-8000-00000d1801'
         || lpad(p_n::text, 2, '0') || '/original';
$$;
-- The object a storage upload would leave (completeUpload writes size + mimetype, F4).
create function pg_temp.pgtap_object(p_name text,
                                     p_metadata jsonb default '{"size": 100, "mimetype": "application/pdf"}',
                                     p_owner text default 'feed0000-0000-4000-8000-000000001801',
                                     p_bucket text default 'documents')
returns void
language sql
as $$
  insert into storage.objects (bucket_id, name, owner_id, metadata)
  values (p_bucket, p_name, p_owner, p_metadata);
$$;
select pg_temp.pgtap_object(pg_temp.pgtap_path(n)) from generate_series(1, 4) as n;
-- Outside the policy's reach: the same path in another bucket, and non-matching names.
select pg_temp.pgtap_object(pg_temp.pgtap_path(1), p_bucket => 'pgtap-other');
select pg_temp.pgtap_object(pg_temp.pgtap_path(1) || '/x');
select pg_temp.pgtap_object(upper(pg_temp.pgtap_path(1)));

-- How many rows of `p_name` in `p_bucket` the current role and settings can read.
create function pg_temp.pgtap_reads(p_name text, p_bucket text default 'documents')
returns bigint
language sql
as $$
  select count(*) from storage.objects o where o.bucket_id = p_bucket and o.name = p_name;
$$;
create function pg_temp.pgtap_as(p_user uuid)
returns void
language sql
as $$
  select set_config('request.jwt.claims',
    pg_catalog.json_build_object('sub', p_user, 'role', 'authenticated')::text, true);
$$;
create function pg_temp.pgtap_op(p_operation text)
returns void
language sql
as $$
  select set_config('storage.operation', p_operation, true);
$$;

-- ===== the policy in the catalog =====
select results_eq(
  $$ select policyname::text collate "default", cmd::text collate "default", roles::text collate "default",
            qual is not null, with_check is null
     from pg_policies
     where schemaname = 'storage' and tablename = 'objects' and policyname = 'documents_select_own_pending' $$,
  $$ values ('documents_select_own_pending', 'SELECT', '{authenticated}', true, true) $$,
  'documents_select_own_pending: SELECT for authenticated, USING only'
);
-- The `::uuid` casts sit only in the THEN branch of CASE WHEN (name ~ <regex>), as in the
-- INSERT policy (09): AND doesn't fix the evaluation order.
select ok(
  (select strpos(w, 'CASE') between 1 and strpos(w, 'WHEN (name ~ ''^[0-9a-f]{8}-[0-9a-f]{4}-') - 1
          and strpos(w, 'WHEN (name ~ ''^[0-9a-f]{8}-[0-9a-f]{4}-') < strpos(w, 'THEN (EXISTS')
          and strpos(w, 'THEN (EXISTS') < strpos(w, '::uuid')
   from (select qual as w from pg_policies
         where schemaname = 'storage' and policyname = 'documents_select_own_pending') as p),
  'the read policy casts path segments to uuid only inside CASE WHEN (name ~ <path regex>) THEN'
);

-- ===== the uploader, by storage operation =====
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001801');

-- No operation at all (as a plain SQL client): nothing.
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint,
  'U, storage.operation unset: reads nothing');
select pg_temp.pgtap_op('');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint,
  'U, storage.operation empty: reads nothing');

select pg_temp.pgtap_op('storage.object.get_authenticated');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 1::bigint,
  'U, storage.object.get_authenticated: reads their own pending object');
-- The hosted Smart CDN turns that GET into GET /object/info/authenticated first (16b step 7):
-- storage-api names it without the prefix. A `storage.` prefix is stripped on both sides.
select pg_temp.pgtap_op('object.get_authenticated_info');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 1::bigint,
  'U, object.get_authenticated_info (the CDN''s info): reads their own pending object');
select pg_temp.pgtap_op('storage.object.get_authenticated_info');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 1::bigint,
  'U, storage.object.get_authenticated_info (prefixed): reads their own pending object');
select pg_temp.pgtap_op('object.get_authenticated');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 1::bigint,
  'U, object.get_authenticated (unprefixed): reads their own pending object');

-- Every other route storage-api names refuses (R2: no signed URL can be minted).
select pg_temp.pgtap_op('storage.object.sign');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.sign: nothing (R2)');
select pg_temp.pgtap_op('storage.object.sign_many');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.sign_many: nothing (R2)');
select pg_temp.pgtap_op('storage.object.get_signed');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.get_signed: nothing');
select pg_temp.pgtap_op('storage.object.list');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.list: nothing');
select pg_temp.pgtap_op('storage.object.list_v2');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.list_v2: nothing');
select pg_temp.pgtap_op('storage.object.info_authenticated');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.info_authenticated: nothing');
select pg_temp.pgtap_op('object.head_authenticated_info');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, object.head_authenticated_info (HEAD): nothing');
select pg_temp.pgtap_op('storage.object.info_public');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.info_public: nothing');
select pg_temp.pgtap_op('storage.object.copy');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.copy: nothing');
select pg_temp.pgtap_op('storage.object.upload');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.object.upload: nothing');
select pg_temp.pgtap_op('storage.s3.object.get');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, storage.s3.object.get: nothing');
select pg_temp.pgtap_op('STORAGE.OBJECT.GET_AUTHENTICATED');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, the operation in another case: nothing (exact match)');
select pg_temp.pgtap_op('storage.object.get_authenticated ');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, the operation with a trailing space: nothing');
select pg_temp.pgtap_op('OBJECT.GET_AUTHENTICATED_INFO');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, the info operation in another case: nothing');
select pg_temp.pgtap_op('object.get_authenticated_info ');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, the info operation with a trailing space: nothing');
-- Only one leading `storage.` is stripped, and only that exact prefix.
select pg_temp.pgtap_op('storage.storage.object.get_authenticated');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, a doubled storage. prefix: nothing');
select pg_temp.pgtap_op('storageXobject.get_authenticated');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'U, a prefix without the dot: nothing (the dot is literal)');

-- An upsert onto a new own pending path (x-upsert: true, storage.object.upload) needs SELECT
-- for RETURNING: refused again (P1 found it allowed without the operation clause). The
-- conflict target is storage-api v1.112.1's (dist/storage/database/pg.js, after the
-- objects-current-version-index migration); v1.72.1 used (name, bucket_id).
select pg_temp.pgtap_op('storage.object.upload');
select throws_ok(
  $$ insert into storage.objects (bucket_id, name, owner, owner_id, metadata, version)
     values ('documents', pg_temp.pgtap_path(10), 'feed0000-0000-4000-8000-000000001801',
             'feed0000-0000-4000-8000-000000001801', '{"mimetype": "application/pdf", "contentLength": 5}', 'v1')
     on conflict (bucket_id, name collate "C") where archived_at is null
     do update set metadata = excluded.metadata
     returning * $$,
  '42501', null, 'an upsert to a new own pending path (storage.object.upload) is refused'
);

-- ===== the policy's other clauses, under the GET operation =====
select pg_temp.pgtap_op('storage.object.get_authenticated');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1), 'pgtap-other'), 0::bigint,
  'U: the same path in another bucket: nothing');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1) || '/x'), 0::bigint,
  'U: a name with an extra trailing segment (outside the regex): nothing');
select is(pg_temp.pgtap_reads(upper(pg_temp.pgtap_path(1))), 0::bigint,
  'U: an upper-case name (outside the regex): nothing, and no cast error');
select results_eq(
  $$ select name from storage.objects order by name $$,
  $$ select pg_temp.pgtap_path(n) from generate_series(1, 4) as n order by 1 $$,
  'U reads exactly their four pending objects in documents, nothing else'
);

-- Other callers, under the GET operation.
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001802');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'V (same org): cannot read U''s pending object');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001803');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'W (org B): cannot read U''s pending object');
reset role;
set local role anon;
select set_config('request.jwt.claims', '{"role":"anon"}', true);
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'anon: reads nothing');
reset role;

-- ===== the same clauses under the CDN's info operation =====
set local role authenticated;
select pg_temp.pgtap_op('object.get_authenticated_info');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001801');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1), 'pgtap-other'), 0::bigint,
  'U, info: the same path in another bucket: nothing');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1) || '/x'), 0::bigint,
  'U, info: a name with an extra trailing segment: nothing');
select is(pg_temp.pgtap_reads(upper(pg_temp.pgtap_path(1))), 0::bigint,
  'U, info: an upper-case name: nothing, and no cast error');
select results_eq(
  $$ select name from storage.objects order by name $$,
  $$ select pg_temp.pgtap_path(n) from generate_series(1, 4) as n order by 1 $$,
  'U, info: exactly their four pending objects in documents, nothing else'
);

-- Other callers, under the info operation.
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001802');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'V (same org), info: cannot read U''s pending object');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001803');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'W (org B), info: cannot read U''s pending object');
reset role;
set local role anon;
select set_config('request.jwt.claims', '{"role":"anon"}', true);
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(1)), 0::bigint, 'anon, info: reads nothing');
reset role;

-- ===== once the document leaves awaiting_upload, nobody reads it =====
update public.documents set status = 'received' where id = 'feed0000-0000-4000-8000-00000d180102';
update public.documents set status = 'failed', error_code = 'upload_mismatch'
where id = 'feed0000-0000-4000-8000-00000d180103';
-- Takeover with a late object (sec L-2): the row is now V's, the object still U's.
update public.documents set uploaded_by = 'feed0000-0000-4000-8000-000000001802'
where id = 'feed0000-0000-4000-8000-00000d180104';

set local role authenticated;
select pg_temp.pgtap_op('storage.object.get_authenticated');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001801');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(2)), 0::bigint, 'U: the object of a received document: nothing');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(3)), 0::bigint, 'U: the object of a failed document: nothing');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(4)), 0::bigint,
  'U: their late object at a row taken over by V: nothing');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001802');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(4)), 0::bigint,
  'V: U''s late object at the row V took over: nothing (owner mismatch)');
-- The same under the CDN's info: what the CDN may still hold is ADR 0013's residual risk.
select pg_temp.pgtap_op('object.get_authenticated_info');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001801');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(2)), 0::bigint, 'U, info: the object of a received document: nothing');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(3)), 0::bigint, 'U, info: the object of a failed document: nothing');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(4)), 0::bigint,
  'U, info: their late object at a row taken over by V: nothing');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001802');
select is(pg_temp.pgtap_reads(pg_temp.pgtap_path(4)), 0::bigint,
  'V, info: U''s late object at the row V took over: nothing (owner mismatch)');
select pg_temp.pgtap_op('');
reset role;

-- ===== confirm_upload(uuid, uuid, text): catalog and hardening =====
select ok(to_regprocedure('private.confirm_upload(uuid,uuid)') is null,
  'the 2-arg confirm_upload(uuid, uuid) no longer exists');
select results_eq(
  $$ select pg_get_function_identity_arguments(p.oid), pg_get_function_result(p.oid),
            p.prosecdef, p.proowner::regrole::text, array_to_string(p.proconfig, '|') collate "default"
     from pg_proc p where p.oid = to_regprocedure('private.confirm_upload(uuid,uuid,text)') $$,
  $$ values ('p_org_id uuid, p_document_id uuid, p_object_sha256 text',
             'TABLE(document_id uuid, status text, error_code text)',
             true, 'postgres', 'search_path=""') $$,
  'confirm_upload(uuid, uuid, text): signature, SECURITY DEFINER, owner postgres, search_path empty'
);
select results_eq(
  $$ select array_agg(case when a.grantee = 0 then 'PUBLIC' else a.grantee::regrole::text end
                      order by case when a.grantee = 0 then 'PUBLIC' else a.grantee::regrole::text end
                      collate "C")
     from pg_proc p cross join lateral aclexplode(p.proacl) a
     where p.oid = to_regprocedure('private.confirm_upload(uuid,uuid,text)')
       and a.privilege_type = 'EXECUTE' $$,
  $$ values (array['authenticated', 'postgres']) $$,
  'confirm_upload(uuid, uuid, text): EXECUTE for authenticated (and the owner) only, not PUBLIC'
);
select is_empty(
  $$ select r.rolname from (values ('anon'), ('service_role'), ('po_api'), ('po_worker')) as r (rolname)
     where has_function_privilege(r.rolname, to_regprocedure('private.confirm_upload(uuid,uuid,text)'), 'EXECUTE') $$,
  'confirm_upload(uuid, uuid, text): anon, service_role, po_api and po_worker cannot execute it'
);

-- ===== confirm_upload(uuid, uuid, text): behaviour =====
-- Objects for d10-d16 (owner U unless said): d10 P0400 cases, d11 success, d12 hash
-- mismatch, d13 size mismatch, d14 none, d15 owned by V, d16 null size.
select pg_temp.pgtap_object(pg_temp.pgtap_path(n)) from unnest(array[10, 11, 12]) as n;
select pg_temp.pgtap_object(pg_temp.pgtap_path(13), '{"size": 99, "mimetype": "application/pdf"}');
select pg_temp.pgtap_object(pg_temp.pgtap_path(15), p_owner => 'feed0000-0000-4000-8000-000000001802');
select pg_temp.pgtap_object(pg_temp.pgtap_path(16), '{"size": null, "mimetype": "application/pdf"}');

create function pg_temp.pgtap_confirm(p_n integer, p_sha text,
                                      p_org uuid default 'feed0000-0000-4000-8000-0000000018a0')
returns table (document_id uuid, status text, error_code text)
language sql
as $$
  select * from private.confirm_upload(p_org, ('feed0000-0000-4000-8000-00000d1801' || lpad(p_n::text, 2, '0'))::uuid, p_sha);
$$;
-- The stored hash of document n, and a different well-formed one.
create function pg_temp.pgtap_sha(p_n integer) returns text language sql immutable
as $$ select lpad(p_n::text, 64, '0') $$;
create function pg_temp.pgtap_other_sha(p_n integer) returns text language sql immutable
as $$ select lpad(p_n::text, 64, 'f') $$;

set local role authenticated;

-- Caller first: a non-member with a malformed hash still gets P0403.
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001803');
select throws_ok($$ select * from pg_temp.pgtap_confirm(10, 'bad') $$, 'P0403', 'not authorized',
  'a non-member with a malformed hash: P0403 (caller checked first)');
select throws_ok($$ select * from pg_temp.pgtap_confirm(11, pg_temp.pgtap_sha(11)) $$, 'P0403', 'not authorized',
  'a non-member with the right hash: P0403');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001802');
select throws_ok($$ select * from pg_temp.pgtap_confirm(11, pg_temp.pgtap_sha(11)) $$, 'P0403', 'not authorized',
  'a member who is not the uploader, with the right hash: P0403 (sec N5)');

-- p_object_sha256 must be 64 lower-case hex digits.
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001801');
select throws_ok($$ select * from pg_temp.pgtap_confirm(10, null) $$, 'P0400', 'invalid input',
  'a null hash: P0400');
select throws_ok($$ select * from pg_temp.pgtap_confirm(10, upper(pg_temp.pgtap_other_sha(10))) $$, 'P0400', 'invalid input',
  'an upper-case hash: P0400');
select throws_ok($$ select * from pg_temp.pgtap_confirm(10, repeat('a', 63)) $$, 'P0400', 'invalid input',
  'a 63-character hash: P0400');
select throws_ok($$ select * from pg_temp.pgtap_confirm(10, repeat('a', 65)) $$, 'P0400', 'invalid input',
  'a 65-character hash: P0400');
select throws_ok($$ select * from pg_temp.pgtap_confirm(10, repeat('g', 64)) $$, 'P0400', 'invalid input',
  'a non-hex hash: P0400');
select throws_ok($$ select * from pg_temp.pgtap_confirm(10, repeat('a', 64) || E'\n') $$, 'P0400', 'invalid input',
  'a hash with a trailing newline: P0400');

-- The existing P0409 checks still come first, whatever the hash.
select throws_ok($$ select * from pg_temp.pgtap_confirm(14, pg_temp.pgtap_other_sha(14)) $$, 'P0409', 'upload missing',
  'no object, with a different hash: P0409 (not a mismatch)');
select throws_ok($$ select * from pg_temp.pgtap_confirm(15, pg_temp.pgtap_other_sha(15)) $$, 'P0409', 'upload missing',
  'an object owned by another member, with a different hash: P0409');
select throws_ok($$ select * from pg_temp.pgtap_confirm(16, pg_temp.pgtap_sha(16)) $$, 'P0409', 'upload missing',
  'a null size, with the right hash: P0409');

-- Mismatches return failed / upload_mismatch (committed, not raised).
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(12, pg_temp.pgtap_other_sha(12)) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$,
  'matching size and type but a different hash: upload_mismatch (sec M2)');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(13, pg_temp.pgtap_sha(13)) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$,
  'the right hash but a different size: upload_mismatch (the size check still applies)');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(12, pg_temp.pgtap_sha(12)) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$,
  'a retry with the right hash on a mismatched document returns it unchanged');

-- Success, then idempotent whatever (well-formed) hash is passed.
select results_eq($$ select document_id, status, error_code from pg_temp.pgtap_confirm(11, pg_temp.pgtap_sha(11)) $$,
  $$ values ('feed0000-0000-4000-8000-00000d180111'::uuid, 'received'::text, null::text) $$,
  'the right hash, size and type: received');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(11, pg_temp.pgtap_other_sha(11)) $$,
  $$ values ('received'::text, null::text) $$,
  'a second confirm with another hash returns received unchanged (idempotent)');
reset role;

select results_eq(
  $$ select id, status, error_code from public.documents
     where id in (select ('feed0000-0000-4000-8000-00000d1801' || lpad(n::text, 2, '0'))::uuid
                  from generate_series(10, 16) as n)
     order by id $$,
  $$ values ('feed0000-0000-4000-8000-00000d180110'::uuid, 'awaiting_upload'::text, null::text),
            ('feed0000-0000-4000-8000-00000d180111'::uuid, 'received'::text, null::text),
            ('feed0000-0000-4000-8000-00000d180112'::uuid, 'failed'::text, 'upload_mismatch'::text),
            ('feed0000-0000-4000-8000-00000d180113'::uuid, 'failed'::text, 'upload_mismatch'::text),
            ('feed0000-0000-4000-8000-00000d180114'::uuid, 'awaiting_upload'::text, null::text),
            ('feed0000-0000-4000-8000-00000d180115'::uuid, 'awaiting_upload'::text, null::text),
            ('feed0000-0000-4000-8000-00000d180116'::uuid, 'awaiting_upload'::text, null::text) $$,
  'stored: P0400 and P0409 left their documents pending; the mismatches failed; the match received'
);
select results_eq(
  $$ select j.document_id, j.status, j.attempts from public.jobs j
     where j.org_id = 'feed0000-0000-4000-8000-0000000018a0' $$,
  $$ values ('feed0000-0000-4000-8000-00000d180111'::uuid, 'queued'::text, 0) $$,
  'exactly one queued job, for the received document only (none for a hash mismatch)'
);

select * from finish();
rollback;
