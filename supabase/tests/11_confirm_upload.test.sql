-- M1 PR 10: private.confirm_upload (ADR 0014, OD20, sec N1/N4/N5): caller and uploader
-- checks, the object read from storage.objects by the definer, P0409 vs upload_mismatch,
-- received + one queued job, idempotent retries.
-- PR 13: confirm_upload(uuid, uuid, text). Every call here passes the document's own
-- sha256 (lpad(n, 64, '0')), so these cases are unchanged; the hash cases are in pgTAP 18.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(30);

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000001101', 'uploader1101@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001102', 'reviewer1102@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001103', 'reviewer1103@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000011a0', 'Confirm A', 'pgtap-confirm-a'),
  ('feed0000-0000-4000-8000-0000000011b0', 'Confirm B', 'pgtap-confirm-b');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000011a0', 'feed0000-0000-4000-8000-000000001101', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000011a0', 'feed0000-0000-4000-8000-000000001102', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000011b0', 'feed0000-0000-4000-8000-000000001103', 'reviewer');

-- The bucket exists from the storage migration on; created here only if missing (T14).
insert into storage.buckets (id, name) values ('documents', 'documents') on conflict (id) do nothing;
insert into storage.buckets (id, name) values ('pgtap-other', 'pgtap-other');

-- Twelve pending PDFs of 100 bytes uploaded by 1101: d01 ... d12.
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
select v.id, 'feed0000-0000-4000-8000-0000000011a0',
       'feed0000-0000-4000-8000-0000000011a0/' || v.id::text || '/original',
       'application/pdf', lpad(n::text, 64, '0'), 100, 'po.pdf', 'feed0000-0000-4000-8000-000000001101'
from generate_series(1, 12) as n
cross join lateral (select ('feed0000-0000-4000-8000-00000d1101' || lpad(n::text, 2, '0'))::uuid as id) as v;

-- The object a storage upload would leave (completeUpload writes size + mimetype, F4).
create function pg_temp.pgtap_object(p_n integer, p_metadata jsonb,
                                     p_owner text default 'feed0000-0000-4000-8000-000000001101',
                                     p_bucket text default 'documents')
returns void
language sql
as $$
  insert into storage.objects (bucket_id, name, owner_id, metadata)
  select p_bucket, d.storage_path, p_owner, p_metadata
  from public.documents d
  where d.id = ('feed0000-0000-4000-8000-00000d1101' || lpad(p_n::text, 2, '0'))::uuid;
$$;
select pg_temp.pgtap_object(2, '{"size": 100, "mimetype": "application/pdf"}', 'feed0000-0000-4000-8000-000000001102');
select pg_temp.pgtap_object(3, '{"mimetype": "application/pdf", "contentLength": 100}');
select pg_temp.pgtap_object(4, '{"size": 100}');
select pg_temp.pgtap_object(5, '{"size": 100, "mimetype": "application/pdf"}', p_bucket => 'pgtap-other');
select pg_temp.pgtap_object(6, '{"size": 99, "mimetype": "application/pdf"}');
select pg_temp.pgtap_object(7, '{"size": 100, "mimetype": "image/png"}');
select pg_temp.pgtap_object(8, '{"size": 100, "mimetype": "text/html"}');
select pg_temp.pgtap_object(9, '{"size": "12a", "mimetype": "application/pdf"}');
select pg_temp.pgtap_object(10, '{"size": 20971521, "mimetype": "application/pdf"}');
select pg_temp.pgtap_object(11, '{"size": 100, "mimetype": "application/pdf", "eTag": "x"}');
select pg_temp.pgtap_object(12, '{"size": null, "mimetype": "application/pdf"}');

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
create function pg_temp.pgtap_confirm(p_n integer, p_org uuid default 'feed0000-0000-4000-8000-0000000011a0')
returns table (document_id uuid, status text, error_code text)
language sql
as $$
  select * from private.confirm_upload(p_org, ('feed0000-0000-4000-8000-00000d1101' || lpad(p_n::text, 2, '0'))::uuid,
                                       lpad(p_n::text, 64, '0'));
$$;

set local role authenticated;

-- ===== caller (P0403, identical for every refusal) =====
select pg_temp.pgtap_as(null);
select throws_ok($$ select * from pg_temp.pgtap_confirm(11) $$, 'P0403', 'not authorized', 'no sub claim is refused');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001101', true);
select throws_ok($$ select * from pg_temp.pgtap_confirm(11) $$, 'P0403', 'not authorized', 'an anonymous uploader is refused');
-- sec L2: the uploader named only by the legacy request.jwt.claim.sub, or claims.sub and
-- claim.sub naming different members.
select set_config('request.jwt.claims', '', true);
select set_config('request.jwt.claim.sub', 'feed0000-0000-4000-8000-000000001101', true);
select throws_ok($$ select * from pg_temp.pgtap_confirm(11) $$, 'P0403', 'not authorized',
  'the uploader named only by the legacy request.jwt.claim.sub is refused');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001102');
select throws_ok($$ select * from pg_temp.pgtap_confirm(11) $$, 'P0403', 'not authorized',
  'claims.sub (another member) differing from claim.sub (the uploader) is refused');
select set_config('request.jwt.claim.sub', '', true);
-- sec L-A: the singular legacy request.jwt.claim (which auth.jwt() prefers) doesn't count.
select set_config('request.jwt.claims', '', true);
select set_config('request.jwt.claim', '{"sub":"feed0000-0000-4000-8000-000000001101","role":"authenticated"}', true);
select set_config('request.jwt.claim.sub', 'feed0000-0000-4000-8000-000000001101', true);
select throws_ok($$ select * from pg_temp.pgtap_confirm(11) $$, 'P0403', 'not authorized',
  'the uploader named only by the legacy request.jwt.claim and claim.sub is refused');
select set_config('request.jwt.claim', '', true);
select set_config('request.jwt.claim.sub', '', true);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001103');
select throws_ok($$ select * from pg_temp.pgtap_confirm(11) $$, 'P0403', 'not authorized', 'a non-member is refused');
select throws_ok(
  $$ select * from pg_temp.pgtap_confirm(11, 'feed0000-0000-4000-8000-0000000011b0') $$,
  'P0403', 'not authorized', 'a member of org B naming org B is refused (the document is in A)'
);
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001102');
select throws_ok($$ select * from pg_temp.pgtap_confirm(11) $$, 'P0403', 'not authorized',
  'a member of the org who is not the uploader is refused (sec N5)');
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001101');
select throws_ok($$ select * from pg_temp.pgtap_confirm(99) $$, 'P0403', 'not authorized',
  'a nonexistent document gets the identical error');

-- ===== the object is missing or incomplete: P0409, the document stays pending =====
select throws_ok($$ select * from pg_temp.pgtap_confirm(1) $$, 'P0409', 'upload missing', 'no object: P0409');
select throws_ok($$ select * from pg_temp.pgtap_confirm(2) $$, 'P0409', 'upload missing',
  'an object owned by another user: P0409 (sec N1)');
select throws_ok($$ select * from pg_temp.pgtap_confirm(3) $$, 'P0409', 'upload missing',
  'metadata without size: P0409 (sec N4)');
select throws_ok($$ select * from pg_temp.pgtap_confirm(4) $$, 'P0409', 'upload missing',
  'metadata without mimetype: P0409 (sec N4)');
select throws_ok($$ select * from pg_temp.pgtap_confirm(5) $$, 'P0409', 'upload missing',
  'an object at the same path in another bucket does not count');
select throws_ok($$ select * from pg_temp.pgtap_confirm(12) $$, 'P0409', 'upload missing',
  'a JSON null size counts as missing');
select results_eq(
  $$ select count(*) from public.documents
     where id in (select ('feed0000-0000-4000-8000-00000d1101' || lpad(n::text, 2, '0'))::uuid
                  from unnest(array[1, 2, 3, 4, 5, 12]) as n)
       and status = 'awaiting_upload' $$,
  $$ values (6::bigint) $$,
  'every P0409 left its document awaiting_upload'
);

-- ===== present, non-matching values: failed / upload_mismatch, returned (not raised) =====
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(6) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$, 'size differs from size_bytes: upload_mismatch');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(7) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$, 'mimetype differs from mime: upload_mismatch');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(8) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$, 'a mimetype outside the six: upload_mismatch');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(9) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$, 'a non-numeric size: upload_mismatch (Q-PR10-19)');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(10) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$, 'a size over 20971520: upload_mismatch');
select results_eq($$ select status, error_code from pg_temp.pgtap_confirm(6) $$,
  $$ values ('failed'::text, 'upload_mismatch'::text) $$, 'a retry on a mismatched document returns it unchanged');

-- ===== success =====
select results_eq(
  $$ select document_id, status, error_code from pg_temp.pgtap_confirm(11) $$,
  $$ values ('feed0000-0000-4000-8000-00000d110111'::uuid, 'received'::text, null::text) $$,
  'a matching object: the document becomes received'
);
select results_eq(
  $$ select status, error_code from pg_temp.pgtap_confirm(11) $$,
  $$ values ('received'::text, null::text) $$,
  'a second confirm returns received unchanged (idempotent)'
);
-- The definer read storage.objects although this role has no SELECT policy on it (T10).
select is_empty(
  $$ select 1 from storage.objects where bucket_id = 'documents' $$,
  'the uploader cannot read storage.objects directly'
);
reset role;

select results_eq(
  $$ select status, error_code from public.documents
     where id in ('feed0000-0000-4000-8000-00000d110106', 'feed0000-0000-4000-8000-00000d110111')
     order by id $$,
  $$ values ('failed'::text, 'upload_mismatch'::text), ('received'::text, null::text) $$,
  'the mismatch and the success are both stored'
);
select results_eq(
  $$ select j.org_id, j.type, j.status, j.attempts, j.lock_token
     from public.jobs j where j.document_id = 'feed0000-0000-4000-8000-00000d110111' $$,
  $$ values ('feed0000-0000-4000-8000-0000000011a0'::uuid, 'extract_document'::text, 'queued'::text, 0, null::uuid) $$,
  'exactly one queued job with 0 attempts, after two confirms'
);
select is_empty(
  $$ select 1 from public.jobs j join public.documents d on d.id = j.document_id
     where d.org_id = 'feed0000-0000-4000-8000-0000000011a0' and d.status <> 'received' $$,
  'no job for any refused or mismatched document'
);
select is(
  (select received_at <= now() and received_at = created_at from public.documents
   where id = 'feed0000-0000-4000-8000-00000d110111'),
  true,
  'received_at stays the registration time (Q-PR10-13)'
);

select pg_temp.pgtap_object(1, '{"size": 100, "mimetype": "application/pdf"}');
set local role authenticated;
select pg_temp.pgtap_as('feed0000-0000-4000-8000-000000001101');
select results_eq(
  $$ select status from pg_temp.pgtap_confirm(1) $$,
  $$ values ('received'::text) $$,
  'after a P0409 the retry succeeds once the object is there'
);
reset role;

select * from finish();
rollback;
