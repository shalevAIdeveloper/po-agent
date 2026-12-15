-- M1 PR 14 (plan Q-PR14-2 (b), D2a, D3; owner 2026-12-15): the private bucket `parses`
-- for the worker's parse record, <org_id>/<document_id>/parse.v1.json (ADR 0014, OD13).
--
-- `documents` keeps its six upload types (its bucket-level check is what still guards a
-- signed upload, ADR 0013 "PR 10 verification" 1), so the JSON record lives here.
--
-- The parse record is document content (the exact text the model read). Owner condition:
--   - private, with a size and a type limit on the row itself;
--   - NO policy on storage.objects for it: no member can read, sign, list, write, update
--     or delete a `parses` object, through the Storage API or SQL;
--   - server-side access only: the worker, with SUPABASE_SECRET_KEY (dev only, P4), which
--     bypasses RLS. The API never reaches it and never holds that key (plan D2a).
-- Retention and deletion: Follow-up M1-PARSES-RETENTION (before the pilot).
--
-- The limits are the constants of apps/api/app/worker/storage.py (a pytest pins them).
-- A plain insert: a pre-existing bucket must fail loudly, not be adopted.
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values ('parses', 'parses', false, 20971520, array['application/json']);
