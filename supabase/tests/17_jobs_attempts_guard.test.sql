-- M1 PR 12: M1-ATTEMPTS (PR 11 `sec` L-1) and the requeue cap (owner, 2026-12-13, option
-- (a); plan docs/plans/m1-pr12.md D1, D1a, D2). As po_worker, attempts and requeues change
-- only as one requeue: attempts - 1 and requeues + 1 with running -> queued. postgres (so
-- claim_job, a postgres-owned definer) is unrestricted; any other role is refused.
-- This file acts as po_worker through SET ROLE, so session_user stays postgres while
-- current_user is po_worker: it pins the current_user half of D2 (a session_user guard
-- would let these through). The real-login half is
-- apps/api/tests/worker/test_attempts_guard_integration.py.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(39);

insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000017a0', 'Attempts A', 'pgtap-attempts-a');

-- Job n is feed0000-0000-4000-8000-00000b17<nnnn>, its document ...00000d17<nnnn>.
create function pg_temp.pgtap_jid(p_n integer)
returns uuid
language sql
as $$ select ('feed0000-0000-4000-8000-00000b17' || lpad(p_n::text, 4, '0'))::uuid $$;
create function pg_temp.pgtap_did(p_n integer)
returns uuid
language sql
as $$ select ('feed0000-0000-4000-8000-00000d17' || lpad(p_n::text, 4, '0'))::uuid $$;
-- A received document with a queued job (as confirm_upload leaves them).
create function pg_temp.pgtap_job(p_n integer)
returns uuid
language plpgsql
as $$
declare
  v_org uuid := 'feed0000-0000-4000-8000-0000000017a0';
begin
  insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename)
  values (pg_temp.pgtap_did(p_n), v_org, v_org::text || '/' || pg_temp.pgtap_did(p_n)::text || '/original',
          'application/pdf', lpad(p_n::text, 64, '0'), 100, 'po.pdf');
  update public.documents set status = 'received' where id = pg_temp.pgtap_did(p_n);
  insert into public.jobs (id, org_id, document_id) values (pg_temp.pgtap_jid(p_n), v_org, pg_temp.pgtap_did(p_n));
  return pg_temp.pgtap_jid(p_n);
end;
$$;
-- As postgres: job n running at p_attempts attempts and p_requeues requeues.
create function pg_temp.pgtap_running(p_n integer, p_attempts integer, p_requeues integer)
returns void
language sql
as $$
  update public.jobs set status = 'running' where id = pg_temp.pgtap_jid(p_n) and status = 'queued';
  update public.jobs
  set attempts = p_attempts, requeues = p_requeues, locked_at = now(),
      locked_by = 'pgtap-worker', lock_token = gen_random_uuid()
  where id = pg_temp.pgtap_jid(p_n);
$$;

select pg_temp.pgtap_job(n) from generate_series(1, 9) as n;

-- Acting as po_worker: postgres has ADMIN on it (probe W1); these grants roll back.
grant po_worker to postgres with inherit false, set true;
grant po_api to postgres with inherit false, set true;
grant usage on schema extensions to po_worker, po_api;

-- ===== the column and the trigger =====
select col_type_is('public', 'jobs', 'requeues', 'integer', 'jobs.requeues is an integer');
select col_not_null('public', 'jobs', 'requeues', 'jobs.requeues is not null');
select col_default_is('public', 'jobs', 'requeues', '0', 'jobs.requeues defaults to 0');
select is(
  (select pg_get_constraintdef(c.oid) from pg_constraint c
   where c.conrelid = 'public.jobs'::regclass and c.conname = 'jobs_requeues_range'),
  'CHECK (((requeues >= 0) AND (requeues <= 20)))',
  'jobs_requeues_range: 0..20 (Python MAX_REQUEUES = 20 reads this number)'
);
select results_eq(
  $$ select t.tgenabled::text, (t.tgtype & 1) = 1, (t.tgtype & 2) = 2, (t.tgtype & 16) = 16,
            t.tgattr::text, p.oid = 'private.jobs_attempts_guard()'::regprocedure
     from pg_trigger t join pg_proc p on p.oid = t.tgfoid
     where t.tgrelid = 'public.jobs'::regclass and t.tgname = 'jobs_attempts_guard' $$,
  $$ values ('O'::text, true, true, true, ''::text, true) $$,
  'jobs_attempts_guard: enabled, FOR EACH ROW, BEFORE, UPDATE, no column list'
);
-- BEFORE triggers fire in name order: one sorting after the guard that assigned these
-- columns would get past it (`sec` PR 12 L-2). Comparisons inside the guard don't count.
select is_empty(
  $$ select p.proname::text from pg_trigger t join pg_proc p on p.oid = t.tgfoid
     where t.tgrelid = 'public.jobs'::regclass and not t.tgisinternal
       and p.oid <> 'private.jobs_attempts_guard()'::regprocedure
       and p.prosrc ~* '\mnew\.(attempts|requeues)\s*:?=' $$,
  'no other trigger function on public.jobs assigns new.attempts or new.requeues'
);
select ok(
  not has_function_privilege('po_worker', 'private.jobs_attempts_guard()', 'EXECUTE')
  and not has_function_privilege('po_api', 'private.jobs_attempts_guard()', 'EXECUTE')
  and not has_function_privilege('authenticated', 'private.jobs_attempts_guard()', 'EXECUTE')
  and not has_function_privilege('anon', 'private.jobs_attempts_guard()', 'EXECUTE')
  and not has_function_privilege('service_role', 'private.jobs_attempts_guard()', 'EXECUTE'),
  'nobody but the owner can execute jobs_attempts_guard()'
);

-- ===== insert guard: requeues starts at 0 =====
select throws_ok(
  $$ insert into public.jobs (org_id, document_id, requeues)
     values ('feed0000-0000-4000-8000-0000000017a0', 'feed0000-0000-4000-8000-00000d170009', 1) $$,
  '23514', 'invalid initial state', 'insert: requeues other than 0 is refused'
);

-- ===== as po_worker (session_user postgres, current_user po_worker) =====
select pg_temp.pgtap_running(1, 2, 0);
select pg_temp.pgtap_running(2, 2, 0);
select pg_temp.pgtap_running(3, 2, 0);
select pg_temp.pgtap_running(4, 2, 0);
select pg_temp.pgtap_running(5, 2, 0);
select pg_temp.pgtap_running(6, 2, 20);
update public.jobs set status = 'running' where id = pg_temp.pgtap_jid(7);
update public.jobs set status = 'queued', attempts = 1, requeues = 0 where id = pg_temp.pgtap_jid(7);
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000017a0', true);
set local role po_worker;

select is(
  session_user::text || '/' || current_user::text,
  'postgres/po_worker',
  'this file pins current_user: session_user is postgres, current_user po_worker'
);

-- The one allowed change.
select lives_ok(
  $$ update public.jobs set status = 'queued', attempts = attempts - 1, requeues = requeues + 1
     where id = pg_temp.pgtap_jid(1) $$,
  'po_worker: a requeue (attempts - 1, requeues + 1, running -> queued) passes'
);
select results_eq(
  $$ select status, attempts, requeues from public.jobs where id = pg_temp.pgtap_jid(1) $$,
  $$ values ('queued'::text, 1, 1) $$,
  'the requeued job is queued with attempts 1 and requeues 1'
);
-- Changes that leave attempts and requeues alone.
select lives_ok(
  $$ update public.jobs set status = 'queued', run_after = now() + interval '30 seconds',
            last_error = 'llm_unavailable', attempts = attempts
     where id = pg_temp.pgtap_jid(2) $$,
  'po_worker: a transient requeue (attempts unchanged) passes'
);
select lives_ok(
  $$ update public.jobs set run_after = now() where id = pg_temp.pgtap_jid(3) $$,
  'po_worker: run_after alone passes'
);
select lives_ok(
  $$ update public.jobs set attempts = attempts, requeues = requeues where id = pg_temp.pgtap_jid(3) $$,
  'po_worker: attempts and requeues set to themselves pass'
);

-- attempts without the matching requeues, or the wrong shape.
select throws_ok(
  $$ update public.jobs set status = 'queued', attempts = attempts - 1 where id = pg_temp.pgtap_jid(3) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: attempts - 1 without requeues + 1 is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'queued', requeues = requeues + 1 where id = pg_temp.pgtap_jid(3) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: requeues + 1 without attempts - 1 is refused'
);
select throws_ok(
  $$ update public.jobs set attempts = attempts - 1, requeues = requeues + 1 where id = pg_temp.pgtap_jid(3) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: a requeue without a status change is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'failed', last_error = 'llm_refusal', attempts = attempts - 1, requeues = requeues + 1
     where id = pg_temp.pgtap_jid(3) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: attempts - 1 with running -> failed is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'succeeded', attempts = attempts - 1, requeues = requeues + 1
     where id = pg_temp.pgtap_jid(3) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: attempts - 1 with running -> succeeded is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'queued', attempts = attempts - 2, requeues = requeues + 1
     where id = pg_temp.pgtap_jid(3) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: attempts - 2 is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'queued', attempts = 0, requeues = requeues + 1 where id = pg_temp.pgtap_jid(4) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: a reset of attempts to 0 (from 2) is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'queued', attempts = attempts - 1, requeues = requeues + 2
     where id = pg_temp.pgtap_jid(4) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: requeues + 2 is refused'
);
select throws_ok(
  $$ update public.jobs set status = 'queued', attempts = attempts - 1, requeues = 0
     where id = pg_temp.pgtap_jid(4) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: attempts - 1 with requeues reset to 0 is refused'
);
select throws_ok(
  $$ update public.jobs set attempts = attempts + 1 where id = pg_temp.pgtap_jid(4) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: attempts + 1 is refused (only claim_job counts)'
);
select throws_ok(
  $$ update public.jobs set status = 'queued', attempts = attempts + 1, requeues = requeues + 1
     where id = pg_temp.pgtap_jid(4) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: attempts + 1 with running -> queued is refused'
);
select throws_ok(
  $$ update public.jobs set requeues = 0 where id = pg_temp.pgtap_jid(1) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: a reset of requeues to 0 is refused'
);
select throws_ok(
  $$ update public.jobs set attempts = attempts - 1, requeues = requeues + 1 where id = pg_temp.pgtap_jid(7) $$,
  '42501', 'attempts change not allowed for this role', 'po_worker: from queued, a requeue is refused'
);
-- At the cap: the shape is right, the check refuses it.
select throws_ok(
  $$ update public.jobs set status = 'queued', attempts = attempts - 1, requeues = requeues + 1
     where id = pg_temp.pgtap_jid(6) $$,
  '23514', null, 'po_worker: a 21st requeue is refused by jobs_requeues_range'
);
select lives_ok(
  $$ update public.jobs set status = 'failed', last_error = 'requeue_limit_reached' where id = pg_temp.pgtap_jid(6) $$,
  'po_worker: at the cap the job ends failed with requeue_limit_reached'
);
reset role;

-- ===== the definer path (current_user postgres inside claim_job) =====
update public.jobs set status = 'succeeded' where status = 'running' and org_id = 'feed0000-0000-4000-8000-0000000017a0';
update public.jobs set run_after = now() + interval '1 day' where status = 'queued' and org_id = 'feed0000-0000-4000-8000-0000000017a0';
-- Only job 8 is due, and nothing else in the database may be (claim_job is global FIFO).
update public.jobs set run_after = now() - interval '1 minute' where id = pg_temp.pgtap_jid(8);
select is(
  (select count(*) from public.jobs j
   where j.status = 'queued' and j.run_after <= now() and j.attempts < j.max_attempts),
  1::bigint,
  'only job 8 is due before the claim'
);
set local role po_worker;
select is(
  (select c.job_id from private.claim_job('pgtap-claimer', 1500) c),
  pg_temp.pgtap_jid(8),
  'claim_job as po_worker claims job 8'
);
reset role;
select results_eq(
  $$ select status, attempts, requeues from public.jobs where id = pg_temp.pgtap_jid(8) $$,
  $$ values ('running'::text, 1, 0) $$,
  'claim_job takes attempts 0 -> 1 through the guard (postgres inside the definer)'
);
update public.jobs set locked_at = now() - interval '1501 seconds' where id = pg_temp.pgtap_jid(8);
set local role po_worker;
select is(
  (select c.job_id from private.claim_job('pgtap-claimer', 1500) c),
  pg_temp.pgtap_jid(8),
  'claim_job reclaims job 8 after its lease expired'
);
reset role;
select is(
  (select attempts from public.jobs where id = pg_temp.pgtap_jid(8)),
  2,
  'the reclaim takes attempts 1 -> 2 through the guard'
);

-- ===== as postgres =====
select lives_ok(
  $$ update public.jobs set attempts = 0, requeues = 5 where id = pg_temp.pgtap_jid(5) $$,
  'postgres: any change within the checks passes'
);
select throws_ok(
  $$ update public.jobs set attempts = -1 where id = pg_temp.pgtap_jid(5) $$,
  '23514', null, 'postgres: attempts below 0 is still refused by jobs_attempts_range'
);
select throws_ok(
  $$ update public.jobs set requeues = 21 where id = pg_temp.pgtap_jid(5) $$,
  '23514', null, 'postgres: requeues above 20 is refused by jobs_requeues_range'
);

-- ===== any other role (Q-PR12-1) =====
-- Grants and a policy that roll back, so only the trigger can refuse.
grant select (id, attempts, requeues, status), update (attempts, requeues) on public.jobs to po_api;
create policy pgtap_jobs_po_api on public.jobs for all to po_api using (true) with check (true);
set local role po_api;
select throws_ok(
  $$ update public.jobs set attempts = attempts - 1 where id = pg_temp.pgtap_jid(5) $$,
  '42501', 'attempts change not allowed for this role', 'po_api with an UPDATE grant: attempts change refused by the trigger'
);
select throws_ok(
  $$ update public.jobs set requeues = requeues + 1 where id = pg_temp.pgtap_jid(5) $$,
  '42501', 'attempts change not allowed for this role', 'po_api with an UPDATE grant: requeues change refused by the trigger'
);
reset role;

select * from finish();
rollback;
