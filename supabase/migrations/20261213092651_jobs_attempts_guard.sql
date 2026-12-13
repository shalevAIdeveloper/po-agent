-- M1 PR 12 (plan docs/plans/m1-pr12.md D1, D1a, D2): M1-ATTEMPTS (PR 11 `sec` L-1) and the
-- requeue cap (owner, 2026-12-13, option (a)).
--
-- po_worker may write jobs.attempts (a configuration or deferred requeue gives the attempt
-- back, ADR 0013). Without a guard it could set any value from 0 to max_attempts, so a queue
-- bug could requeue a failing job forever. This migration:
--   1. adds jobs.requeues, 0..20: how many times a run gave its attempt back;
--   2. lets po_worker change attempts or requeues only as one requeue: attempts - 1 and
--      requeues + 1 together with running -> queued. Anything else is 42501. A 21st requeue
--      is 23514 (jobs_requeues_range): the worker ends the run final with
--      requeue_limit_reached before that, the check is the backstop;
--   3. requires requeues = 0 on insert (jobs_insert_guard, replaced, not edited).
--
-- current_user, not session_user (D2): claim_job is SECURITY DEFINER owned by postgres, so
-- inside it current_user = postgres and its attempts + 1 passes, while the worker's own
-- statements run as po_worker. session_user would refuse every real claim, and would let
-- through any postgres session that did SET ROLE po_worker. The status and insert guards
-- of PR 10 use the same rule. Any role other than postgres and po_worker is refused
-- (Q-PR12-1, fail closed like the status guards).

alter table public.jobs
  add column requeues integer not null default 0,
  add constraint jobs_requeues_range check (requeues between 0 and 20);

comment on column public.jobs.requeues is
  'Configuration and deferred requeues of this job (attempt given back), at most 20 (M1 PR 12).';

-- po_worker reads it to decide the cap and writes it in the requeue (ADR 0004 column lists).
grant select (requeues) on table public.jobs to po_worker;
grant update (requeues) on table public.jobs to po_worker;

create function private.jobs_attempts_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if new.attempts is not distinct from old.attempts
     and new.requeues is not distinct from old.requeues then
    return new;
  end if;

  if current_user = 'postgres' then
    return new;
  end if;

  if current_user = 'po_worker'
     and old.status = 'running'
     and new.status = 'queued'
     and new.attempts = old.attempts - 1
     and new.requeues = old.requeues + 1 then
    return new;
  end if;

  raise exception 'attempts change not allowed for this role' using errcode = '42501';
end;
$$;

revoke all on function private.jobs_attempts_guard()
  from public, anon, authenticated, service_role, po_api, po_worker;

-- No column list: it fires on every UPDATE, whatever columns the statement names. BEFORE
-- triggers fire in name order, so a trigger sorting after this one that assigned
-- NEW.attempts or NEW.requeues would get past it: pgTAP 17 checks that no other trigger
-- function on public.jobs assigns either (`sec` PR 12 L-2).
create trigger jobs_attempts_guard
  before update on public.jobs
  for each row execute function private.jobs_attempts_guard();

-- Same body as PR 10's, plus requeues = 0 (CREATE OR REPLACE keeps owner and grants).
create or replace function private.jobs_insert_guard()
returns trigger
language plpgsql
set search_path = ''
as $$
begin
  if current_user <> 'postgres' then
    raise exception 'insert not allowed for this role' using errcode = '42501';
  end if;
  if new.status is distinct from 'queued'
     or new.attempts is distinct from 0
     or new.requeues is distinct from 0
     or new.locked_at is not null
     or new.locked_by is not null
     or new.lock_token is not null then
    raise exception 'invalid initial state' using errcode = '23514';
  end if;
  return new;
end;
$$;
