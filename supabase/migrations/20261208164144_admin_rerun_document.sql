-- M1 PR 10 (ADR 0014 "Operator re-run", qa N3): the only failed -> received path.
-- Called by its owner `postgres` over the admin connection (operator tool, PR 16a), never
-- through the Data API: no client role gets EXECUTE. Audited in the same transaction.

-- Expand-only: no existing row can violate the wider list.
alter table private.admin_audit_log drop constraint admin_audit_log_action_valid;
alter table private.admin_audit_log add constraint admin_audit_log_action_valid
  check (action in ('add_member', 'rerun_document'));

create function private.admin_rerun_document(p_document_id uuid, p_actor text, p_reason text)
returns table (document_id uuid, job_id uuid)
language plpgsql
security definer
set search_path = ''
as $$
#variable_conflict use_column
declare
  v_doc public.documents%rowtype;
  v_job_id pg_catalog.uuid;
begin
  -- 1. The audit table's own bounds (actor 1-200, reason 3-500 after trimming).
  if not coalesce(
    pg_catalog.char_length(pg_catalog.btrim(p_actor)) between 1 and 200
    and pg_catalog.char_length(pg_catalog.btrim(p_reason)) between 3 and 500,
    false
  ) then
    raise exception 'invalid input' using errcode = 'P0400';
  end if;

  -- 2. Isolation: the live-job check below must see jobs committed while it waited.
  if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'requires READ COMMITTED' using errcode = 'P0425';
  end if;

  -- 3. Lock the document.
  select d.* into v_doc
  from public.documents d
  where d.id = p_document_id
  for update;

  -- 4. Only a failed document whose file is fine and that has no live job.
  if not found then
    raise exception 'not rerunnable' using errcode = 'P0422';
  end if;
  if v_doc.status <> 'failed'
     or v_doc.error_code = 'upload_mismatch'
     or exists (
       select 1 from public.jobs j
       where j.org_id = v_doc.org_id
         and j.document_id = v_doc.id
         and j.status in ('queued', 'running')
     ) then
    raise exception 'not rerunnable' using errcode = 'P0422';
  end if;

  -- 5. received again, a new queued job, the old extraction untouched, one audit row.
  update public.documents d
  set status = 'received', error_code = null, updated_at = pg_catalog.now()
  where d.id = v_doc.id;

  insert into public.jobs as j (org_id, document_id)
  values (v_doc.org_id, v_doc.id)
  returning j.id into v_job_id;

  insert into private.admin_audit_log (action, actor, reason, org_id, details)
  values (
    'rerun_document', pg_catalog.btrim(p_actor), pg_catalog.btrim(p_reason), v_doc.org_id,
    pg_catalog.jsonb_build_object('document_id', v_doc.id)
  );

  return query select v_doc.id, v_job_id;
end;
$$;

revoke all on function private.admin_rerun_document(uuid, text, text)
  from public, anon, authenticated, service_role, po_api;
