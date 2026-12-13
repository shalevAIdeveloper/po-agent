-- M1 PR 13 (plan docs/plans/m1-pr13.md D1, Q-PR13-1/2 (a); ADR 0013 "Storage", ADR 0014
-- "Upload"): the API's SHA-256 check of the object before confirm.
--   1. documents_select_own_pending: the uploader may read back their own object while its
--      document is awaiting_upload (amends OD21 for that one case), so the API can hash an
--      object that storage reports as "already exists" before confirming it.
--   2. private.confirm_upload gains p_object_sha256: the hash of the bytes known to be at the
--      path. A hash differing from documents.sha256 ends failed / upload_mismatch with no
--      job, like today's size/type mismatch. The 2-arg function is dropped, so an API that
--      forgot the check cannot confirm at all. Not expand-only (ADR 0008), but nothing hosted
--      has the 2-arg function (OD1: m1/engine is applied nowhere) and no running code calls it.
-- pgTAP 18 pins both; 09, 11, 13 and 14 follow the new inventory and signature.

-- ---------------------------------------------------------------------------
-- 1. Storage SELECT policy.
--
-- The storage.operation clause (owner decision 2026-12-14, plan P1 option 1, R2): storage-api
-- sets `storage.operation` to the route's name in the same transaction as its RLS query
-- (dist/internal/database/postgres/scope.js; names from dist/http/routes/operations.js,
-- v1.72.1). The policy passes only 'storage.object.get_authenticated', the direct GET with
-- the caller's JWT. Without it SELECT would also let the uploader sign a download URL
-- (`storage.object.sign`, `sign_many`), and the signed download reads as superuser with no
-- policy, so that URL would keep working after received or failed for any lifetime the
-- uploader chose (P1). It also refuses list, list_v2, info, copy and an upsert
-- (`storage.object.upload` with x-upsert: true onto a new path needs SELECT for RETURNING).
-- The setting is chosen by storage-api from the route, never by the client. If a storage-api
-- upgrade renames or stops setting it, the value is null or different and the policy is
-- false: the read-back fails closed (the API answers upload_incomplete, nothing confirmed)
-- and the integration tests go red (R7).
--
-- No time window: once the document is received or failed nobody can read the object again
-- (OD21 holds for everything else; M3-SIGNED-URLS unchanged). After a takeover with a late
-- object (sec L-2) the object's owner no longer matches the row's uploader, so neither reads.
--
-- Every cast sits behind CASE, as in documents_insert_own_pending: AND doesn't fix the
-- evaluation order, so a bare `::uuid` could raise 22P02 before the regex refuses.
-- ---------------------------------------------------------------------------
create policy documents_select_own_pending
  on storage.objects
  for select
  to authenticated
  using (
    bucket_id = 'documents'
    and owner_id = (select auth.uid())::text
    and (select pg_catalog.current_setting('storage.operation', true)) = 'storage.object.get_authenticated'
    and case
      when objects.name ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/original$'
      then exists (
        -- Runs as the caller, under documents' RLS: the uploader's own pending row only.
        select 1
        from public.documents d
        where d.org_id = (split_part(objects.name, '/', 1))::uuid
          and d.id = (split_part(objects.name, '/', 2))::uuid
          and d.status = 'awaiting_upload'
          and d.uploaded_by = (select auth.uid())
          and d.org_id in (select private.user_org_ids())
      )
      else false
    end
  );

-- ---------------------------------------------------------------------------
-- 2. confirm_upload(uuid, uuid, text). The body is PR 10's (20261208163826) plus the
-- p_object_sha256 input check (step 2, P0400 `invalid input`, ADR 0014's table) and the hash
-- comparison after the size/type checks (step 8). Same hardening: SECURITY DEFINER owned by
-- postgres, search_path '', every name schema-qualified, fixed P0xxx codes and messages never
-- echoing a value, EXECUTE for authenticated only.
-- ---------------------------------------------------------------------------
drop function private.confirm_upload(uuid, uuid);

create function private.confirm_upload(p_org_id uuid, p_document_id uuid, p_object_sha256 text)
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

  -- 2. Input: the SHA-256 of the bytes at the path, as register_document's p_sha256. A null
  -- makes the expression null, which is refused too.
  if not coalesce(p_object_sha256 ~ '^[0-9a-f]{64}$', false) then
    raise exception 'invalid input' using errcode = 'P0400';
  end if;

  -- 3. Only the uploader confirms (sec N5); a nonexistent document looks the same.
  if not exists (
    select 1 from public.documents d
    where d.id = p_document_id and d.org_id = p_org_id and d.uploaded_by = v_user_id
  ) then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;

  -- 4. Isolation.
  if pg_catalog.current_setting('transaction_isolation') <> 'read committed' then
    raise exception 'requires READ COMMITTED' using errcode = 'P0425';
  end if;

  -- 5. Lock the document. Re-check the uploader: a takeover may have committed meanwhile.
  select d.* into v_doc
  from public.documents d
  where d.id = p_document_id and d.org_id = p_org_id
  for update;
  if not found or v_doc.uploaded_by is distinct from v_user_id then
    raise exception 'not authorized' using errcode = 'P0403';
  end if;

  -- 6. Already past awaiting_upload: an idempotent retry (whatever hash is passed).
  if v_doc.status <> 'awaiting_upload' then
    return query select v_doc.id, v_doc.status, v_doc.error_code;
    return;
  end if;

  -- 7. The object at the document's own path (never a parameter), uploaded by the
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

  -- 8. Present but not matching: the file itself is wrong (Q-PR10-19 for a non-numeric
  -- size). Nested so the cast only runs on a validated string. Then the bytes: the caller's
  -- hash of the object must be the registered one (sec M2: other bytes of the same size and
  -- type uploaded to the own pending path directly).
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
  if not v_mismatch then
    v_mismatch := p_object_sha256 is distinct from v_doc.sha256;
  end if;

  if v_mismatch then
    update public.documents d
    set status = 'failed', error_code = 'upload_mismatch', updated_at = pg_catalog.now()
    where d.id = v_doc.id;
    return query select v_doc.id, 'failed'::pg_catalog.text, 'upload_mismatch'::pg_catalog.text;
    return;
  end if;

  -- 9. Received, and its job in the same transaction.
  update public.documents d
  set status = 'received', updated_at = pg_catalog.now()
  where d.id = v_doc.id;
  insert into public.jobs as j (org_id, document_id) values (v_doc.org_id, v_doc.id);

  return query select v_doc.id, 'received'::pg_catalog.text, null::pg_catalog.text;
end;
$$;

revoke all on function private.confirm_upload(uuid, uuid, text)
  from public, anon, authenticated, service_role, po_api, po_worker;
grant execute on function private.confirm_upload(uuid, uuid, text) to authenticated;
