-- M1 PR 10 (ADR 0013 "Storage", OD8, OD20, OD21; plan D5, Q-PR10-1..4): the `documents`
-- bucket and its only storage policy.
--
-- The bucket row itself carries the size and type limits (owner, 2026-12-08): a signed
-- upload URL skips RLS (F5), and the bucket is what still enforces them there. The values
-- are the constants of apps/api/app/extraction/inputs/limits.py (pytest P1/P2).
-- A plain insert: a pre-existing bucket must fail loudly, not be adopted.
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values (
  'documents',
  'documents',
  false,
  20971520,
  array[
    'application/pdf', 'image/png', 'image/jpeg', 'message/rfc822',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'text/csv'
  ]
);

-- INSERT only (no SELECT, UPDATE or DELETE for anyone: OD8, OD21). A plain upload
-- (x-upsert: false) needs nothing else; an upsert needs SELECT and UPDATE, so it is refused
-- (F3, probe T6/T7).
--
-- At check time storage-api's metadata holds only {mimetype, contentLength}, both
-- client-declared (F4, probe T1/T9). So both `size` and `contentLength` are bounded,
-- null-tolerant (Q-PR10-1), never compared with the declared size (Q-PR10-2); the real
-- enforcement is the bucket's limits plus confirm_upload's check of the final `size`.
--
-- Every cast sits behind CASE: AND doesn't fix the evaluation order, so a bare `::uuid` or
-- `::bigint` could raise 22P02 before the regex refuses.
create policy documents_insert_own_pending
  on storage.objects
  for insert
  to authenticated
  with check (
    bucket_id = 'documents'
    -- Q-PR10-3: the object is stored as the caller's (confirm_upload compares it again).
    and owner_id = (select auth.uid())::text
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
          -- Registered or resumed in the last 45 minutes: a signed upload URL lives 2 h and
          -- skips RLS on upload, so 45 min + 2 h + upload stays under the 3 h takeover age
          -- and the object can't land after another member took the row over (sec M-A).
          and d.updated_at > pg_catalog.now() - interval '45 minutes'
          and d.org_id in (select private.user_org_ids())
      )
      else false
    end
    and case
      when metadata ->> 'size' is null then true
      when metadata ->> 'size' ~ '^[0-9]{1,12}$' then (metadata ->> 'size')::bigint <= 20971520
      else false
    end
    and case
      when metadata ->> 'contentLength' is null then true
      when metadata ->> 'contentLength' ~ '^[0-9]{1,12}$' then (metadata ->> 'contentLength')::bigint <= 20971520
      else false
    end
    and (
      metadata ->> 'mimetype' is null
      or metadata ->> 'mimetype' in (
        'application/pdf', 'image/png', 'image/jpeg', 'message/rfc822',
        'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'text/csv'
      )
    )
  );
