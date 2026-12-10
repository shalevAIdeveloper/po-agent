-- M1 PR 11: private.claim_job (ADR 0013 "Job queue", plan D2): hardening, EXECUTE for
-- po_worker only, P0400 inputs, the lease clamp, the queued claim and its order, the
-- reclaim with a new fencing token and the stale run's extraction failed, the bounded
-- sweep, the only cross-org read, the 8 s statement_timeout, and Q-PR11-4's jobs check.
-- P0425 is in 14 (isolation is set at BEGIN).
-- Times are relative to now(), which claim_job shares (one transaction). Most calls run as
-- postgres: inside the definer current_user is postgres whoever calls, so the behaviour is
-- the same; the EXECUTE and cross-org cases call as po_worker.
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(51);

insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000016a0', 'Claim A', 'pgtap-claim-a'),
  ('feed0000-0000-4000-8000-0000000016b0', 'Claim B', 'pgtap-claim-b');

-- A received document with a queued job, as confirm_upload leaves them. Job n is
-- feed0000-0000-4000-8000-00000b16<nnnn>, its document ...00000d16<nnnn>.
create function pg_temp.pgtap_job(p_n integer, p_org uuid)
returns uuid
language plpgsql
as $$
declare
  v_doc uuid := ('feed0000-0000-4000-8000-00000d16' || lpad(p_n::text, 4, '0'))::uuid;
  v_job uuid := ('feed0000-0000-4000-8000-00000b16' || lpad(p_n::text, 4, '0'))::uuid;
begin
  insert into public.documents (id, org_id, storage_path, mime, sha256, size_bytes, original_filename)
  values (v_doc, p_org, p_org::text || '/' || v_doc::text || '/original', 'application/pdf',
          lpad(p_n::text, 64, '0'), 100, 'po.pdf');
  update public.documents set status = 'received' where id = v_doc;
  insert into public.jobs (id, org_id, document_id) values (v_job, p_org, v_doc);
  return v_job;
end;
$$;
create function pg_temp.pgtap_jid(p_n integer)
returns uuid
language sql
as $$ select ('feed0000-0000-4000-8000-00000b16' || lpad(p_n::text, 4, '0'))::uuid $$;
create function pg_temp.pgtap_did(p_n integer)
returns uuid
language sql
as $$ select ('feed0000-0000-4000-8000-00000d16' || lpad(p_n::text, 4, '0'))::uuid $$;
-- A run that claimed job n p_age seconds ago, at attempt p_attempts.
create function pg_temp.pgtap_running(p_n integer, p_age integer, p_attempts integer)
returns void
language sql
as $$
  update public.jobs set status = 'running' where id = pg_temp.pgtap_jid(p_n) and status = 'queued';
  update public.jobs
  set locked_at = now() - make_interval(secs => p_age), attempts = p_attempts,
      locked_by = 'old-worker', lock_token = gen_random_uuid()
  where id = pg_temp.pgtap_jid(p_n);
$$;
-- Take every live job out of the queue between scenarios (claim_job is global FIFO).
create function pg_temp.pgtap_retire()
returns void
language sql
as $$
  update public.jobs set status = 'running' where status = 'queued';
  update public.jobs set status = 'succeeded' where status = 'running';
$$;

-- Acting as po_worker: postgres has ADMIN on it (probe W1); these grants roll back.
grant po_worker to postgres with inherit false, set true;
grant po_api to postgres with inherit false, set true;
grant usage on schema extensions to po_worker, po_api;

-- ===== hardening =====
select results_eq(
  $$ select pg_get_function_identity_arguments(p.oid) collate "default",
            pg_get_function_result(p.oid) collate "default", l.lanname::text collate "default"
     from pg_proc p join pg_language l on l.oid = p.prolang
     where p.oid = to_regprocedure('private.claim_job(text,integer)') $$,
  $$ values ('p_worker text, p_lease_seconds integer',
             'TABLE(job_id uuid, org_id uuid, document_id uuid, type text, lock_token uuid)',
             'plpgsql') $$,
  'claim_job(p_worker text, p_lease_seconds integer) returns ids and the token only'
);
select is(
  (select proowner::regrole::text from pg_proc where oid = to_regprocedure('private.claim_job(text,integer)')),
  'postgres',
  'claim_job is owned by postgres'
);
select ok(
  (select prosecdef from pg_proc where oid = to_regprocedure('private.claim_job(text,integer)')),
  'claim_job is SECURITY DEFINER'
);
select is(
  (select proconfig from pg_proc where oid = to_regprocedure('private.claim_job(text,integer)')),
  array['search_path=""'],
  'claim_job pins search_path to empty and sets nothing else'
);
select results_eq(
  $$ select a.grantee::regrole::text collate "C"
     from pg_proc p cross join lateral aclexplode(p.proacl) a
     where p.oid = to_regprocedure('private.claim_job(text,integer)') and a.privilege_type = 'EXECUTE'
     order by 1 $$,
  $$ values ('po_worker'::text collate "C"), ('postgres') $$,
  'EXECUTE on claim_job: po_worker and the owner only (no PUBLIC)'
);
set local role authenticated;
select throws_ok($$ select * from private.claim_job('worker-1', 1500) $$, '42501', null, 'authenticated cannot call claim_job');
reset role;
set local role anon;
select throws_ok($$ select * from private.claim_job('worker-1', 1500) $$, '42501', null, 'anon cannot call claim_job');
reset role;
set local role service_role;
select throws_ok($$ select * from private.claim_job('worker-1', 1500) $$, '42501', null, 'service_role cannot call claim_job');
reset role;
set local role po_api;
select throws_ok($$ select * from private.claim_job('worker-1', 1500) $$, '42501', null, 'po_api cannot call claim_job');
reset role;
set local role po_worker;
select is_empty($$ select * from private.claim_job('worker-1', 1500) $$, 'po_worker calls claim_job; an empty queue gives no row');
reset role;

-- ===== inputs (P0400, before anything else) =====
select throws_ok($$ select * from private.claim_job('', 1500) $$, 'P0400', 'invalid input', 'p_worker empty');
select throws_ok($$ select * from private.claim_job(repeat('a', 65), 1500) $$, 'P0400', 'invalid input', 'p_worker of 65 characters');
select throws_ok($$ select * from private.claim_job('Worker-1', 1500) $$, 'P0400', 'invalid input', 'p_worker upper case');
select throws_ok($$ select * from private.claim_job('worker_1', 1500) $$, 'P0400', 'invalid input', 'p_worker with an underscore');
select throws_ok($$ select * from private.claim_job('worker 1', 1500) $$, 'P0400', 'invalid input', 'p_worker with a space');
select throws_ok($$ select * from private.claim_job('worker-1' || chr(10), 1500) $$, 'P0400', 'invalid input', 'p_worker with a trailing newline');
select throws_ok($$ select * from private.claim_job(null, 1500) $$, 'P0400', 'invalid input', 'p_worker null');
select throws_ok($$ select * from private.claim_job('worker-1', null) $$, 'P0400', 'invalid input', 'p_lease_seconds null (refused, not clamped)');
select lives_ok($$ select * from private.claim_job(repeat('a', 64), 1500) $$, 'p_worker of 64 characters is accepted');

-- ===== Q-PR11-4: a queued job always has an attempt left =====
select pg_temp.pgtap_job(1, 'feed0000-0000-4000-8000-0000000016a0');
update public.jobs set max_attempts = 1 where id = pg_temp.pgtap_jid(1);
select throws_ok(
  $$ update public.jobs set attempts = 1 where id = pg_temp.pgtap_jid(1) $$,
  '23514', null, 'a queued job with attempts = max_attempts is refused (jobs_queued_has_attempt_left)'
);
select pg_temp.pgtap_retire();

-- ===== queued claim: order run_after, then created_at; across orgs =====
select pg_temp.pgtap_job(n, case when n = 12 then 'feed0000-0000-4000-8000-0000000016b0'::uuid
                                 else 'feed0000-0000-4000-8000-0000000016a0'::uuid end)
from generate_series(11, 15) as n;
update public.jobs set run_after = now() - interval '10 seconds' where id = pg_temp.pgtap_jid(11);
update public.jobs set run_after = now() - interval '20 seconds' where id = pg_temp.pgtap_jid(12);
update public.jobs set run_after = now() + interval '1 hour' where id = pg_temp.pgtap_jid(13);
update public.jobs set run_after = now() - interval '5 seconds', created_at = now() - interval '1 second' where id = pg_temp.pgtap_jid(14);
update public.jobs set run_after = now() - interval '5 seconds', created_at = now() - interval '2 seconds' where id = pg_temp.pgtap_jid(15);

-- As po_worker with no org setting: org B's job comes back (the only cross-org read).
set local role po_worker;
select results_eq(
  $$ select job_id, org_id, document_id, type, lock_token is not null from private.claim_job('worker-a', 1500) $$,
  $$ values (pg_temp.pgtap_jid(12), 'feed0000-0000-4000-8000-0000000016b0'::uuid, pg_temp.pgtap_did(12),
             'extract_document'::text, true) $$,
  'po_worker, no org setting: the oldest due job is org B''s, returned with its ids and a token'
);
reset role;
select results_eq(
  $$ select status, attempts, locked_by, locked_at = now(), lock_token is not null, updated_at = now()
     from public.jobs where id = pg_temp.pgtap_jid(12) $$,
  $$ values ('running'::text, 1, 'worker-a'::text, true, true, true) $$,
  'the claim: queued -> running through the definer, attempts + 1, locked_by, locked_at, a token'
);
select is((select job_id from private.claim_job('worker-a', 1500)), pg_temp.pgtap_jid(11), 'next: run_after 10 s ago');
select is((select job_id from private.claim_job('worker-a', 1500)), pg_temp.pgtap_jid(15), 'same run_after: the earlier created_at first');
select is((select job_id from private.claim_job('worker-a', 1500)), pg_temp.pgtap_jid(14), 'then the later created_at');
select is_empty($$ select * from private.claim_job('worker-a', 1500) $$, 'a job due in the future is not claimed; nothing due gives no row');
select is(
  (select count(distinct lock_token) from public.jobs
   where id in (pg_temp.pgtap_jid(11), pg_temp.pgtap_jid(12), pg_temp.pgtap_jid(14), pg_temp.pgtap_jid(15))),
  4::bigint,
  'every claim gets its own lock_token'
);
select pg_temp.pgtap_retire();

-- ===== reclaim of an expired lease =====
select pg_temp.pgtap_job(n, 'feed0000-0000-4000-8000-0000000016a0') from generate_series(21, 22) as n;
select pg_temp.pgtap_running(21, 1600, 1);
select pg_temp.pgtap_running(22, 100, 1);
update public.documents set status = 'extracting' where id in (pg_temp.pgtap_did(21), pg_temp.pgtap_did(22));
create temporary table pgtap_old (job uuid, token uuid) on commit drop;
insert into pgtap_old select id, lock_token from public.jobs where id = pg_temp.pgtap_jid(21);
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000016a0', true);
set local role po_worker;
insert into public.extractions (org_id, document_id, job_id, parse_path)
select 'feed0000-0000-4000-8000-0000000016a0', pg_temp.pgtap_did(n), pg_temp.pgtap_jid(n), 'p'
from generate_series(21, 22) as n;
reset role;

select is((select job_id from private.claim_job('new-worker', 1500)), pg_temp.pgtap_jid(21), 'a running job whose lease expired is reclaimed');
select results_eq(
  $$ select j.status, j.attempts, j.locked_by, j.lock_token is not null, j.lock_token <> o.token, j.locked_at = now()
     from public.jobs j join pgtap_old o on o.job = j.id $$,
  $$ values ('running'::text, 2, 'new-worker'::text, true, true, true) $$,
  'reclaim: running -> running, attempts + 1, the new locked_by, a new lock_token'
);
select results_eq(
  $$ select status, error_code, finished_at is not null from public.extractions where job_id = pg_temp.pgtap_jid(21) $$,
  $$ values ('failed'::text, 'lease_expired'::text, true) $$,
  'reclaim: the stale run''s running extraction is failed / lease_expired'
);
select results_eq(
  $$ select status, error_code from public.extractions where job_id = pg_temp.pgtap_jid(22) $$,
  $$ values ('running'::text, null::text) $$,
  'reclaim: another document''s running extraction is untouched'
);
select results_eq(
  $$ select status, error_code from public.documents where id = pg_temp.pgtap_did(21) $$,
  $$ values ('extracting'::text, null::text) $$,
  'reclaim: the document stays extracting'
);
select is_empty($$ select * from private.claim_job('new-worker', 1500) $$, 'a lease that has not expired is not reclaimed');
select pg_temp.pgtap_retire();

-- ===== the lease clamp (1500 .. 7200) =====
select pg_temp.pgtap_job(31, 'feed0000-0000-4000-8000-0000000016a0');
update public.jobs set max_attempts = 10 where id = pg_temp.pgtap_jid(31);
select pg_temp.pgtap_running(31, 1499, 1);
select is_empty($$ select * from private.claim_job('worker-c', 60) $$, 'lease 60 is raised to 1500: locked 1499 s ago is not reclaimed');
select pg_temp.pgtap_running(31, 1501, 1);
select is((select job_id from private.claim_job('worker-c', 60)), pg_temp.pgtap_jid(31), 'lease 60 -> 1500: locked 1501 s ago is reclaimed');
select pg_temp.pgtap_running(31, 7199, 1);
select is_empty($$ select * from private.claim_job('worker-c', 100000) $$, 'lease 100000 is cut to 7200: locked 7199 s ago is not reclaimed');
select pg_temp.pgtap_running(31, 7201, 1);
select is((select job_id from private.claim_job('worker-c', 100000)), pg_temp.pgtap_jid(31), 'lease 100000 -> 7200: locked 7201 s ago is reclaimed');
select pg_temp.pgtap_running(31, 1700, 1);
select is_empty($$ select * from private.claim_job('worker-c', 1800) $$, 'lease 1800 is used as given: locked 1700 s ago is not reclaimed');
select pg_temp.pgtap_retire();

-- ===== sweep of exhausted jobs =====
-- 41: received (never got past it), org A; 42: extracting with a running extraction, org B;
-- 43: exhausted but its lease has not expired.
select pg_temp.pgtap_job(41, 'feed0000-0000-4000-8000-0000000016a0');
select pg_temp.pgtap_job(42, 'feed0000-0000-4000-8000-0000000016b0');
select pg_temp.pgtap_job(43, 'feed0000-0000-4000-8000-0000000016a0');
select pg_temp.pgtap_running(41, 1600, 3);
select pg_temp.pgtap_running(42, 1700, 3);
select pg_temp.pgtap_running(43, 100, 3);
update public.documents set status = 'extracting' where id in (pg_temp.pgtap_did(42), pg_temp.pgtap_did(43));
select set_config('po.worker_org_id', 'feed0000-0000-4000-8000-0000000016b0', true);
set local role po_worker;
insert into public.extractions (org_id, document_id, job_id, parse_path)
values ('feed0000-0000-4000-8000-0000000016b0', pg_temp.pgtap_did(42), pg_temp.pgtap_jid(42), 'p');
reset role;

select is_empty($$ select * from private.claim_job('worker-s', 1500) $$, 'an exhausted job is swept, never claimed');
select results_eq(
  $$ select id, status, last_error from public.jobs where id in (pg_temp.pgtap_jid(41), pg_temp.pgtap_jid(42), pg_temp.pgtap_jid(43)) order by id $$,
  $$ values (pg_temp.pgtap_jid(41), 'failed'::text, 'lease_expired'::text),
            (pg_temp.pgtap_jid(42), 'failed', 'lease_expired'),
            (pg_temp.pgtap_jid(43), 'running', null) $$,
  'sweep: expired exhausted jobs -> failed / lease_expired; one whose lease has not expired stays'
);
select results_eq(
  $$ select id, status, error_code from public.documents where id in (pg_temp.pgtap_did(41), pg_temp.pgtap_did(42), pg_temp.pgtap_did(43)) order by id $$,
  $$ values (pg_temp.pgtap_did(41), 'failed'::text, 'lease_expired'::text),
            (pg_temp.pgtap_did(42), 'failed', 'lease_expired'),
            (pg_temp.pgtap_did(43), 'extracting', null) $$,
  'sweep: the document received -> failed and extracting -> failed, with lease_expired'
);
select results_eq(
  $$ select status, error_code, finished_at is not null from public.extractions where job_id = pg_temp.pgtap_jid(42) $$,
  $$ values ('failed'::text, 'lease_expired'::text, true) $$,
  'sweep: the job''s running extraction -> failed / lease_expired'
);
select pg_temp.pgtap_retire();

-- ===== bounded sweep (10, oldest lock first) and a claim in the same call, under 8 s =====
select pg_temp.pgtap_job(n, 'feed0000-0000-4000-8000-0000000016a0') from generate_series(51, 62) as n;
-- 51 .. 61 exhausted, 61 the oldest lock and 51 the newest; 62 queued and due.
select pg_temp.pgtap_running(n, 2000 + (n - 50) * 10, 3) from generate_series(51, 61) as n;
create temporary table pgtap_claimed (job uuid) on commit drop;
set local statement_timeout = '8s';
select set_config('pgtap.t0', clock_timestamp()::text, true);
select lives_ok(
  $$ insert into pgtap_claimed select job_id from private.claim_job('worker-s', 1500) $$,
  'a sweep of 10 rows plus a claim runs under statement_timeout = 8s'
);
select ok(
  clock_timestamp() - current_setting('pgtap.t0')::timestamptz < interval '8 seconds',
  'and finishes well within 8 s'
);
reset statement_timeout;
select is((select job from pgtap_claimed), pg_temp.pgtap_jid(62), 'sweep and claim in the same call: the queued job is claimed');
select results_eq(
  $$ select id from public.jobs where id between pg_temp.pgtap_jid(51) and pg_temp.pgtap_jid(61) and status = 'running' $$,
  $$ values (pg_temp.pgtap_jid(51)) $$,
  'at most 10 swept per call, oldest lock first: the newest exhausted job is left'
);
select is_empty($$ select * from private.claim_job('worker-s', 1500) $$, 'the next call sweeps the 11th');
select is(
  (select count(*) from public.jobs
   where id between pg_temp.pgtap_jid(51) and pg_temp.pgtap_jid(61) and status = 'failed' and last_error = 'lease_expired'),
  11::bigint,
  'all 11 exhausted jobs are failed / lease_expired after two calls'
);
select pg_temp.pgtap_retire();

-- ===== the reclaim needs an attempt left too =====
-- The sweep runs first, so only an exhausted job it left behind (the 11th) reaches the
-- reclaim branch. Nothing is queued here, so the claim has no other candidate.
select pg_temp.pgtap_job(n, 'feed0000-0000-4000-8000-0000000016a0') from generate_series(81, 91) as n;
select pg_temp.pgtap_running(n, 2000 + (n - 80) * 10, 3) from generate_series(81, 91) as n;
select is_empty($$ select * from private.claim_job('worker-r', 1500) $$, 'an exhausted job the bounded sweep left behind is not reclaimed');
select results_eq(
  $$ select id, attempts, locked_by from public.jobs
     where id between pg_temp.pgtap_jid(81) and pg_temp.pgtap_jid(91) and status = 'running' $$,
  $$ values (pg_temp.pgtap_jid(81), 3, 'old-worker'::text) $$,
  'it keeps its attempts and its old lock until the next sweep'
);
select pg_temp.pgtap_retire();

-- ===== defence in depth: the queued branch needs an attempt left even without the check =====
alter table public.jobs drop constraint jobs_queued_has_attempt_left;
select pg_temp.pgtap_job(71, 'feed0000-0000-4000-8000-0000000016a0');
update public.jobs set attempts = 3 where id = pg_temp.pgtap_jid(71);
select is_empty($$ select * from private.claim_job('worker-d', 1500) $$, 'a queued job with attempts = max_attempts is not claimed');

select * from finish();
rollback;
