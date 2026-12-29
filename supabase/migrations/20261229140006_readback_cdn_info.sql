-- 16b step 7 (railway.md §8.2; ADR 0013 "Storage", amended): the read-back behind the
-- hosted Smart CDN.
--
-- Hosted (plan Pro, so Smart CDN is on) the uploader's `GET /object/authenticated/...` reaches
-- storage-api as `GET /object/info/authenticated/...` first: route operation
-- `object.get_authenticated_info` (storage-api v1.112.1, dist/http/routes/operations.js
-- GET_AUTH_OBJECT_INFO; no `storage.` prefix, marked legacy). 20261213232829's policy passes
-- only 'storage.object.get_authenticated', so the info answered 404, the read-back failed and
-- the API's resume answered 409 upload_incomplete (fail closed: nothing was confirmed).
--
-- documents_select_own_pending is replaced with the same predicate, except the operation
-- clause, which now passes exactly two operations:
--   storage.object.get_authenticated   the direct GET (the read-back itself; local, no CDN)
--   object.get_authenticated_info      the info the CDN asks first (metadata only: size,
--                                      type, etag, times, version; never the bytes)
-- A leading `storage.` is stripped from the setting and the names compared without it, so
-- either spelling of either name passes and nothing else does (storage-api's own 0058
-- helpers strip the same prefix). Everything else stays refused: sign, sign_many,
-- get_signed, list, list_v2, HEAD on /object/authenticated and /object/<bucket>
-- (`object.head_authenticated_info`), info_public, copy, upload/upsert, s3 (pgTAP 18, the
-- integration tests). storage-api exposes a HEAD for each GET route, so HEAD on the info URLs
-- carries the info operation: headers only, same predicate (`sec` L3, integration test).
-- `GET /object/info/<bucket>/*` shares the info operation with allowInvalidJwt; without a
-- valid JWT the caller is anon, which this `to authenticated` policy never admits.
--
-- Exposure: only the uploader, only their own object, only while its document is
-- awaiting_upload, only in an org they belong to: metadata of bytes they uploaded. After
-- confirm_upload the policy is false in storage-api; what the CDN may still serve from its
-- cache to the same uploader until their JWT expires is ADR 0013's residual risk (the API's
-- read-back adds a unique cache nonce, so it never leaves a reusable cache entry).
--
-- No new migration of an applied one (20261213232829 is applied on dev): drop and create in
-- this file. The Supabase CLI sends a migration file's statements and its history row as one
-- batch in one implicit transaction, so the drop and the create commit together or not at
-- all (no moment without the policy, where reads would fall back to "no policy = no rows").
-- Every cast sits behind CASE, as before.

drop policy documents_select_own_pending on storage.objects;

create policy documents_select_own_pending
  on storage.objects
  for select
  to authenticated
  using (
    bucket_id = 'documents'
    and owner_id = (select auth.uid())::text
    and (
      select pg_catalog.regexp_replace(
        coalesce(pg_catalog.current_setting('storage.operation', true), ''),
        '^storage\.',
        ''
      )
    ) in ('object.get_authenticated', 'object.get_authenticated_info')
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
