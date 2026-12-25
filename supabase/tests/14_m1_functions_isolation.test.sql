-- M1 PR 10: register_document, confirm_upload and admin_rerun_document (and PR 11's claim_job)
-- refuse to run outside READ COMMITTED (P0425, ADR 0014): their lock-then-read steps (org
-- row, document row, job rows) see rows committed while they waited only under READ COMMITTED. Separate file because the
-- isolation level is set at BEGIN. Each P0425 comes after the checks that precede it.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin isolation level repeatable read;
create extension if not exists pgtap with schema extensions;

select plan(13);

insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000001401', 'reviewer1401@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001402', 'nobody1402@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000014a0', 'Isolation A', 'pgtap-isolation-a');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000014a0', 'feed0000-0000-4000-8000-000000001401', 'reviewer');
insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by)
values ('feed0000-0000-4000-8000-00000d140001', 'feed0000-0000-4000-8000-0000000014a0',
        'feed0000-0000-4000-8000-0000000014a0/feed0000-0000-4000-8000-00000d140001/original',
        'application/pdf', repeat('1', 64), 100, 'po.pdf', 'feed0000-0000-4000-8000-000000001401');
update public.documents set status = 'failed', error_code = 'llm_timeout'
where id = 'feed0000-0000-4000-8000-00000d140001';

select is(
  current_setting('transaction_isolation'),
  'repeatable read',
  'this file runs under REPEATABLE READ'
);

-- ===== register_document: caller, then inputs, then isolation =====
set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001402","role":"authenticated"}', true);
select throws_ok(
  $$ select * from private.register_document('feed0000-0000-4000-8000-0000000014a0', repeat('2', 64), 'application/pdf', 100, 'po.pdf', 200) $$,
  'P0403', 'not authorized', 'register_document: a non-member gets P0403 before the isolation check'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001401","role":"authenticated"}', true);
select throws_ok(
  $$ select * from private.register_document('feed0000-0000-4000-8000-0000000014a0', 'bad', 'application/pdf', 100, 'po.pdf', 200) $$,
  'P0400', 'invalid input', 'register_document: invalid input gets P0400 before the isolation check'
);
select throws_ok(
  $$ select * from private.register_document('feed0000-0000-4000-8000-0000000014a0', repeat('2', 64), 'application/pdf', 100, 'po.pdf', 200) $$,
  'P0425', 'requires READ COMMITTED', 'register_document is refused under REPEATABLE READ'
);
select throws_ok(
  $$ select * from private.register_document('feed0000-0000-4000-8000-0000000014a0', repeat('1', 64), 'application/pdf', 100, 'po.pdf', 200) $$,
  'P0425', 'requires READ COMMITTED', 'register_document: an existing sha also gets P0425 (isolation before the duplicate lookup)'
);

-- ===== confirm_upload (PR 13: uuid, uuid, text): caller, input and uploader, then isolation =====
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001402","role":"authenticated"}', true);
select throws_ok(
  $$ select * from private.confirm_upload('feed0000-0000-4000-8000-0000000014a0', 'feed0000-0000-4000-8000-00000d140001', repeat('1', 64)) $$,
  'P0403', 'not authorized', 'confirm_upload: a non-uploader gets P0403 before the isolation check'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001401","role":"authenticated"}', true);
select throws_ok(
  $$ select * from private.confirm_upload('feed0000-0000-4000-8000-0000000014a0', 'feed0000-0000-4000-8000-00000d140001', 'bad') $$,
  'P0400', 'invalid input', 'confirm_upload: a malformed hash gets P0400 before the isolation check'
);
select throws_ok(
  $$ select * from private.confirm_upload('feed0000-0000-4000-8000-0000000014a0', 'feed0000-0000-4000-8000-00000d140001', repeat('1', 64)) $$,
  'P0425', 'requires READ COMMITTED', 'confirm_upload is refused under REPEATABLE READ'
);
reset role;

-- ===== admin_rerun_document (owner only): actor and reason, then isolation =====
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d140001', ' ', 'retry after outage') $$,
  'P0400', 'invalid input', 'admin_rerun_document: a blank actor gets P0400 before the isolation check'
);
select throws_ok(
  $$ select * from private.admin_rerun_document('feed0000-0000-4000-8000-00000d140001', 'ops@po-agent.test', 'retry after outage') $$,
  'P0425', 'requires READ COMMITTED', 'admin_rerun_document is refused under REPEATABLE READ'
);

-- ===== claim_job (PR 11, Q-PR11-3): inputs, then isolation; called as its owner =====
select throws_ok(
  $$ select * from private.claim_job('Bad Worker', 1500) $$,
  'P0400', 'invalid input', 'claim_job: invalid input gets P0400 before the isolation check'
);
select throws_ok(
  $$ select * from private.claim_job('worker-1', 1500) $$,
  'P0425', 'requires READ COMMITTED', 'claim_job is refused under REPEATABLE READ'
);

select results_eq(
  $$ select (select count(*) from public.documents where org_id = 'feed0000-0000-4000-8000-0000000014a0'),
            (select count(*) from public.jobs where org_id = 'feed0000-0000-4000-8000-0000000014a0'),
            (select status from public.documents where id = 'feed0000-0000-4000-8000-00000d140001') $$,
  $$ values (1::bigint, 0::bigint, 'failed'::text) $$,
  'nothing was written'
);

select * from finish();
rollback;
