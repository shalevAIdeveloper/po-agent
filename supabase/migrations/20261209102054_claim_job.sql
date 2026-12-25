-- M1 PR 11 (ADR 0013 "Job queue", steps 1-4; plan D2): private.claim_job, the only
-- cross-org read of po_worker. Alone in this file so `sec` reviews it on its own.
--
-- One short READ COMMITTED transaction, called by the worker (PR 12):
--   1. inputs (P0400) and isolation (P0425);
--   2. sweep: up to 10 running jobs whose lease expired with no attempt left, oldest lock
--      first, skip locked: job failed / lease_expired; its document failed / lease_expired
--      when still received or extracting; its running extraction failed / lease_expired;
--   3. claim one job: queued and due, or running with an expired lease, and an attempt
--      left either way; a new fencing token (lock_token) on every claim; on a reclaim the
--      stale run's running extraction is failed / lease_expired;
--   4. return (job_id, org_id, document_id, type, lock_token) or no row.
--
-- Lock order: jobs -> documents -> extractions, as the worker's fenced transactions.
-- Hardening (pinned by pgTAP 13, 14, 16): SECURITY DEFINER owned by postgres (BYPASSRLS:
-- no policy needed), search_path '', names, built-ins and types schema-qualified, fixed
-- P0xxx codes with fixed messages. The status triggers see current_user = postgres here,
-- so the claim_job transitions (queued -> running, lease_expired) are allowed only here.
-- Output columns share names with table columns: `#variable_conflict use_column` plus
-- alias-qualified columns everywhere.

create function private.claim_job(p_worker text, p_lease_seconds integer)
returns table (job_id uuid, org_id uuid, document_id uuid, type text, lock_token uuid)
language plpgsql
security definer
set search_path = ''
as $$
#variable_conflict use_column
declare
  c_sweep_limit constant integer := 10;
  v_lease interval;
  v_swept record;
  v_job public.jobs%rowtype;
  v_token pg_catalog.uuid;
begin
  -- 1. Inputs. A null makes the whole expression null, which is refused too. The lease is
  -- clamped, never trusted: a caller can't shorten it below 25 min (ADR 0013).
  if not coalesce(p_worker ~ '^[a-z0-9-]{1,64}$' and p_lease_seconds is not null, false) then
    raise exception 'invalid input' using errcode = 'P0400';
  end if;
  if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'requires READ COMMITTED' using errcode = 'P0425';
  end if;
  v_lease := pg_catalog.make_interval(secs => greatest(1500, least(7200, p_lease_seconds)));

  -- 2. Sweep exhausted jobs (bounded, oldest lock first).
  for v_swept in
    select j.id, j.org_id, j.document_id
    from public.jobs j
    where j.status = 'running'
      and j.locked_at < pg_catalog.now() - v_lease
      and j.attempts >= j.max_attempts
    order by j.locked_at
    limit c_sweep_limit
    for update of j skip locked
  loop
    update public.jobs j
    set status = 'failed', last_error = 'lease_expired', updated_at = pg_catalog.now()
    where j.id = v_swept.id;

    update public.documents d
    set status = 'failed', error_code = 'lease_expired', updated_at = pg_catalog.now()
    where d.org_id = v_swept.org_id
      and d.id = v_swept.document_id
      and d.status in ('received', 'extracting');

    update public.extractions e
    set status = 'failed', error_code = 'lease_expired',
        finished_at = pg_catalog.now(), updated_at = pg_catalog.now()
    where e.org_id = v_swept.org_id
      and e.job_id = v_swept.id
      and e.status = 'running';
  end loop;

  -- 3. Claim one job (FIFO across orgs: pilot gate P5).
  select j.* into v_job
  from public.jobs j
  where (j.status = 'queued' and j.run_after <= pg_catalog.now() and j.attempts < j.max_attempts)
     or (j.status = 'running' and j.locked_at < pg_catalog.now() - v_lease and j.attempts < j.max_attempts)
  order by j.run_after, j.created_at
  limit 1
  for update of j skip locked;

  if not found then
    return;
  end if;

  v_token := pg_catalog.gen_random_uuid();
  update public.jobs j
  set status = 'running',
      locked_at = pg_catalog.now(),
      locked_by = p_worker,
      attempts = j.attempts + 1,
      lock_token = v_token,
      updated_at = pg_catalog.now()
  where j.id = v_job.id;

  -- A reclaim (running -> running): the stale run's extraction can never finish.
  if v_job.status = 'running' then
    update public.extractions e
    set status = 'failed', error_code = 'lease_expired',
        finished_at = pg_catalog.now(), updated_at = pg_catalog.now()
    where e.org_id = v_job.org_id
      and e.job_id = v_job.id
      and e.status = 'running';
  end if;

  -- 4. Ids and the token only.
  return query select v_job.id, v_job.org_id, v_job.document_id, v_job.type, v_token;
end;
$$;

revoke all on function private.claim_job(text, integer)
  from public, anon, authenticated, service_role, po_api;
grant execute on function private.claim_job(text, integer) to po_worker;
