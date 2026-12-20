-- Whole-diff sec L-3 before m1/engine -> dev (owner decision 2026-12-20; ADR 0014 "Member
-- columns on documents").
--
-- PR 10 granted `authenticated` SELECT on every column of public.documents, so a member could
-- read through the Data API (PostgREST exposes `public`) what the API never returns:
--   - sha256: a content fingerprint (confirms a guess of a file's content);
--   - storage_path: the object's location;
--   - sender_email: personal data (M6, email intake).
-- Members now get a column list: the API's columns (app/services/documents.py _COLUMNS plus
-- org_id for its filters and the extraction join) and uploaded_by.
--
-- uploaded_by stays readable on purpose (owner, 2026-12-20): both storage policies
-- (documents_insert_own_pending, documents_select_own_pending) read d.uploaded_by in a
-- subquery that runs as the uploading user, so revoking it would refuse every upload.
-- Members seeing who uploaded a document in their own org is accepted (ADR 0014).
--
-- The policies' own references (documents_select_member uses status and uploaded_by) need
-- no column privilege; only columns a query names are checked. The SECURITY DEFINER
-- functions (register_document, confirm_upload, admin_rerun_document, claim_job) run as
-- postgres and are unaffected. po_worker keeps its own column grants (PR 11).
-- pgTAP 20 pins the list; 07 and 10 follow it.

revoke select on table public.documents from authenticated;

grant select (
  id, org_id, source, mime, size_bytes, original_filename, page_count, uploaded_by, status,
  error_code, received_at, created_at, updated_at
) on table public.documents to authenticated;
