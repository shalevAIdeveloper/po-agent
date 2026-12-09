-- M1 PR 10 (ADR 0014 "Upload", OD7, OD20): the only API writes in M1.
--   1. register_document creates the document awaiting_upload (no job);
--   2. the API uploads the object with the caller's JWT;
--   3. confirm_upload checks the object and enqueues the job.
--
-- Hardening (ADR 0014, each item pinned by pgTAP 10, 11, 13, 14): SECURITY DEFINER owned by
-- postgres, search_path '', every name schema-qualified; EXECUTE for authenticated only;
-- fixed P0xxx codes with fixed messages, never echoing a value. Any native SQLSTATE is a
-- bug (the API answers 500). The six MIME types and 20971520 are the constants of
-- apps/api/app/extraction/inputs/limits.py (pytest tests/db/test_migration_constants.py).
--
-- Output columns (document_id, status, error_code) share names with table columns:
-- `#variable_conflict use_column` plus alias-qualified columns everywhere.

create function private.register_document(
  p_org_id uuid,
  p_sha256 text,
  p_mime text,
  p_size_bytes bigint,
  p_original_filename text,
  p_daily_limit integer
)
returns table (document_id uuid, duplicate boolean, status text, error_code text)
language plpgsql
security definer
set search_path = ''
as $$
#variable_conflict use_column
declare
  -- The only bound the database puts on the API's per-org daily limit (sec L9).
  c_daily_ceiling constant integer := 1000;
  v_user_id pg_catalog.uuid := (select auth.uid());
  v_claims pg_catalog.jsonb := nullif(pg_catalog.current_setting('request.jwt.claims', true), '')::pg_catalog.jsonb;
  v_doc public.documents%rowtype;
  v_today bigint;
  v_id pg_catalog.uuid;
begin
  -- 1. Caller. A non-member and a nonexistent org get the identical error (API: 404).
  -- The caller is read from request.jwt.claims (the verified JWT PostgREST sets) only, never
  -- from auth.jwt(), which prefers the singular legacy request.jwt.claim, and auth.uid()
  -- (which also reads the legacy request.jwt.claim.sub) must name the same user (sec L2, L-A).
  if v_user_id is null
     or v_claims is null
     or v_claims ->> 'sub' is distinct from v_user_id::pg_catalog.text
     or coalesce(v_claims ->> 'is_anonymous', 'false') <> 'false' then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;
  if not private.has_org_role(p_org_id, array['owner', 'admin', 'reviewer']) then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;

  -- 2. Inputs. A null anywhere makes the whole expression null, which is refused too.
  if not coalesce(
    p_sha256 ~ '^[0-9a-f]{64}$'
    and p_mime in (
      'application/pdf', 'image/png', 'image/jpeg', 'message/rfc822',
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'text/csv'
    )
    and p_size_bytes between 1 and 20971520
    and pg_catalog.char_length(p_original_filename) between 1 and 255
    and p_original_filename !~ '[[:cntrl:]]'
    and p_daily_limit >= 1,
    false
  ) then
    raise exception 'invalid input' using errcode = 'P0400';
  end if;

  -- 3. The lock-then-count below is race-free only under READ COMMITTED (ADR 0004).
  if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'requires READ COMMITTED' using errcode = 'P0425';
  end if;

  -- 4. Serialize registrations per org (ADR 0003 lock order: org first).
  perform 1 from public.organizations o where o.id = p_org_id for no key update;

  -- 5. Duplicate first (Q10, OD19): no new row, no job, no charge.
  select d.* into v_doc
  from public.documents d
  where d.org_id = p_org_id and d.sha256 = p_sha256
  for update;

  if found then
    if v_doc.status = 'awaiting_upload' then
      -- The caller's own pending upload: resume it, restarting the clock so the storage
      -- policy's 45-minute window opens again for the fresh signed URL (sec M-A).
      if v_doc.uploaded_by = v_user_id then
        update public.documents d set updated_at = pg_catalog.now() where d.id = v_doc.id;
        return query select v_doc.id, false, v_doc.status, v_doc.error_code;
        return;
      end if;
      -- Another member's (or a deleted user's) pending upload, untouched for 3 hours or more
      -- with no object yet: take it over. updated_at restarts the clock (Q-PR10-8; 3 h, sec M1).
      if v_doc.updated_at <= pg_catalog.now() - interval '3 hours'
         and not exists (
           select 1 from storage.objects o
           where o.bucket_id = 'documents' and o.name = v_doc.storage_path
         ) then
        update public.documents d
        set uploaded_by = v_user_id, updated_at = pg_catalog.now()
        where d.id = v_doc.id;
        return query select v_doc.id, false, v_doc.status, v_doc.error_code;
        return;
      end if;
    end if;
    -- Upload in progress by another member (API: 409), or any other status.
    return query select v_doc.id, true, v_doc.status, v_doc.error_code;
    return;
  end if;

  -- 6. Daily cap (Q11, OD14): every status since UTC midnight, awaiting_upload included.
  select pg_catalog.count(*) into v_today
  from public.documents d
  where d.org_id = p_org_id
    and d.created_at >= (pg_catalog.date_trunc('day', pg_catalog.now() at time zone 'utc') at time zone 'utc');
  if v_today >= least(p_daily_limit, c_daily_ceiling) then
    raise exception 'daily limit reached' using errcode = 'P0429';
  end if;

  -- 7. Insert. The storage path is built here, never taken from the caller.
  v_id := pg_catalog.gen_random_uuid();
  insert into public.documents as d
    (id, org_id, source, storage_path, mime, sha256, size_bytes, original_filename, uploaded_by, status)
  values
    (v_id, p_org_id, 'upload', p_org_id::pg_catalog.text || '/' || v_id::pg_catalog.text || '/original', p_mime,
     p_sha256, p_size_bytes, p_original_filename, v_user_id, 'awaiting_upload');

  return query select v_id, false, 'awaiting_upload'::pg_catalog.text, null::pg_catalog.text;
end;
$$;

revoke all on function private.register_document(uuid, text, text, bigint, text, integer)
  from public, anon, authenticated, service_role, po_api;
grant execute on function private.register_document(uuid, text, text, bigint, text, integer)
  to authenticated;

create function private.confirm_upload(p_org_id uuid, p_document_id uuid)
returns table (document_id uuid, status text, error_code text)
language plpgsql
security definer
set search_path = ''
as $$
#variable_conflict use_column
declare
  v_user_id pg_catalog.uuid := (select auth.uid());
  v_claims pg_catalog.jsonb := nullif(pg_catalog.current_setting('request.jwt.claims', true), '')::pg_catalog.jsonb;
  v_doc public.documents%rowtype;
  v_owner_id pg_catalog.text;
  v_metadata pg_catalog.jsonb;
  v_size pg_catalog.text;
  v_mimetype pg_catalog.text;
  v_mismatch boolean;
begin
  -- 1. Caller, as in register_document.
  -- The caller is read from request.jwt.claims (the verified JWT PostgREST sets) only, never
  -- from auth.jwt(), which prefers the singular legacy request.jwt.claim, and auth.uid()
  -- (which also reads the legacy request.jwt.claim.sub) must name the same user (sec L2, L-A).
  if v_user_id is null
     or v_claims is null
     or v_claims ->> 'sub' is distinct from v_user_id::pg_catalog.text
     or coalesce(v_claims ->> 'is_anonymous', 'false') <> 'false' then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;
  if not private.has_org_role(p_org_id, array['owner', 'admin', 'reviewer']) then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;

  -- 2. Only the uploader confirms (sec N5); a nonexistent document looks the same.
  if not exists (
    select 1 from public.documents d
    where d.id = p_document_id and d.org_id = p_org_id and d.uploaded_by = v_user_id
  ) then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;

  -- 3. Isolation.
  if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'requires READ COMMITTED' using errcode = 'P0425';
  end if;

  -- 4. Lock the document. Re-check the uploader: a takeover may have committed meanwhile.
  select d.* into v_doc
  from public.documents d
  where d.id = p_document_id and d.org_id = p_org_id
  for update;
  if not found or v_doc.uploaded_by is distinct from v_user_id then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;

  -- 5. Already past awaiting_upload: an idempotent retry.
  if v_doc.status <> 'awaiting_upload' then
    return query select v_doc.id, v_doc.status, v_doc.error_code;
    return;
  end if;

  -- 6. The object at the document's own path (never a parameter), uploaded by the
  -- uploader (sec N1), with the size and type storage wrote (sec N4). Else retryable.
  select o.owner_id, o.metadata into v_owner_id, v_metadata
  from storage.objects o
  where o.bucket_id = 'documents' and o.name = v_doc.storage_path;
  v_size := v_metadata ->> 'size';
  v_mimetype := v_metadata ->> 'mimetype';
  if not found
     or v_owner_id is distinct from v_doc.uploaded_by::pg_catalog.text
     or v_size is null
     or v_mimetype is null then
    raise exception 'upload missing' using errcode = 'P0409';
  end if;

  -- 7. Present but not matching: the file itself is wrong (Q-PR10-19 for a non-numeric
  -- size). Nested so the cast only runs on a validated string.
  v_mismatch := v_mimetype <> v_doc.mime
    or v_mimetype not in (
      'application/pdf', 'image/png', 'image/jpeg', 'message/rfc822',
      'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'text/csv'
    );
  if not v_mismatch then
    if v_size !~ '^[0-9]{1,12}$' then
      v_mismatch := true;
    else
      v_mismatch := v_size::bigint > 20971520 or v_size::bigint <> v_doc.size_bytes;
    end if;
  end if;

  if v_mismatch then
    update public.documents d
    set status = 'failed', error_code = 'upload_mismatch', updated_at = pg_catalog.now()
    where d.id = v_doc.id;
    return query select v_doc.id, 'failed'::pg_catalog.text, 'upload_mismatch'::pg_catalog.text;
    return;
  end if;

  -- 8. Received, and its job in the same transaction.
  update public.documents d
  set status = 'received', updated_at = pg_catalog.now()
  where d.id = v_doc.id;
  insert into public.jobs as j (org_id, document_id) values (v_doc.org_id, v_doc.id);

  return query select v_doc.id, 'received'::pg_catalog.text, null::pg_catalog.text;
end;
$$;

revoke all on function private.confirm_upload(uuid, uuid)
  from public, anon, authenticated, service_role, po_api;
grant execute on function private.confirm_upload(uuid, uuid) to authenticated;
