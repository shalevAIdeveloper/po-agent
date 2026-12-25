-- M1 PR 10 function hardening (ADR 0014 "Hardening of both functions", "pgTAP pins the
-- owner"): the definer functions and the seven trigger functions, table-driven.
-- PR 11 adds private.claim_job (ADR 0013), EXECUTE for po_worker only.
-- PR 12 adds the trigger function private.jobs_attempts_guard (M1-ATTEMPTS), EXECUTE for nobody.
-- PR 13 replaces private.confirm_upload(uuid, uuid) with confirm_upload(uuid, uuid, text) (plan D1).
-- Fixture convention (ADR 0005): feed0000- ids, pgtap- slugs, @pgtap.test emails.
begin;
create extension if not exists pgtap with schema extensions;

select plan(20);

create temporary table pgtap_m1_functions (sig text primary key, definer boolean not null) on commit drop;
insert into pgtap_m1_functions (sig, definer) values
  ('private.user_org_ids(text[])', true),
  ('private.register_document(uuid,text,text,bigint,text,integer)', true),
  ('private.confirm_upload(uuid,uuid,text)', true),
  ('private.admin_rerun_document(uuid,text,text)', true),
  ('private.claim_job(text,integer)', true),
  ('private.documents_status_guard()', false),
  ('private.jobs_status_guard()', false),
  ('private.jobs_attempts_guard()', false),
  ('private.extractions_status_guard()', false),
  ('private.documents_insert_guard()', false),
  ('private.jobs_insert_guard()', false),
  ('private.extractions_insert_guard()', false),
  ('private.llm_calls_insert_guard()', false);

-- to_regprocedure gives null for a missing function, so a missing one fails every check below.
select is_empty(
  $$ select sig from pgtap_m1_functions where to_regprocedure(sig) is null $$,
  'all thirteen M1 functions exist'
);
select ok(
  to_regprocedure('private.confirm_upload(uuid,uuid)') is null,
  'the PR 10 confirm_upload(uuid, uuid) is gone (PR 13: only the 3-arg signature confirms)'
);

-- ===== signatures (ADR 0014) =====
select results_eq(
  $$ select f.sig, pg_get_function_identity_arguments(p.oid), pg_get_function_result(p.oid)
     from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     where f.definer
     order by f.sig collate "C" $$,
  $$ values
     ('private.admin_rerun_document(uuid,text,text)',
      'p_document_id uuid, p_actor text, p_reason text',
      'TABLE(document_id uuid, job_id uuid)'),
     ('private.claim_job(text,integer)',
      'p_worker text, p_lease_seconds integer',
      'TABLE(job_id uuid, org_id uuid, document_id uuid, type text, lock_token uuid)'),
     ('private.confirm_upload(uuid,uuid,text)',
      'p_org_id uuid, p_document_id uuid, p_object_sha256 text',
      'TABLE(document_id uuid, status text, error_code text)'),
     ('private.register_document(uuid,text,text,bigint,text,integer)',
      'p_org_id uuid, p_sha256 text, p_mime text, p_size_bytes bigint, p_original_filename text, p_daily_limit integer',
      'TABLE(document_id uuid, duplicate boolean, status text, error_code text)'),
     ('private.user_org_ids(text[])',
      'p_roles text[]',
      'SETOF uuid') $$,
  'the five definer functions have ADR 0013/0014''s signatures'
);
select is(
  (select pg_get_expr(p.proargdefaults, 0) || '/' || p.provolatile::text || '/' || l.lanname
   from pg_proc p join pg_language l on l.oid = p.prolang
   where p.oid = 'private.user_org_ids(text[])'::regprocedure),
  'NULL::text[]/s/sql',
  'user_org_ids: p_roles defaults to null, stable, language sql'
);

-- ===== owner, security, search_path =====
select is_empty(
  $$ select f.sig from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     where p.proowner <> 'postgres'::regrole $$,
  'every M1 function is owned by postgres'
);
select is_empty(
  $$ select f.sig from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     where p.prosecdef is distinct from f.definer $$,
  'SECURITY DEFINER exactly for the five functions; the triggers are SECURITY INVOKER'
);
select is_empty(
  $$ select f.sig from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     where p.proconfig is distinct from array['search_path=""'] $$,
  'every M1 function pins search_path to empty and sets nothing else'
);
-- The definer bodies call now() and current_setting() only schema-qualified.
select is_empty(
  $$ select f.sig from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     where f.definer
       and p.prosrc ~ '(^|[^.[:alnum:]_])(now|current_setting|date_trunc|gen_random_uuid)\s*\(' $$,
  'the definer bodies call built-ins schema-qualified (pg_catalog.now(), ...)'
);

-- Non-keyword type names (uuid, text, jsonb, ...) are schema-qualified in casts
-- (`::t`, `CAST(x AS t)`) and in every DECLARE block (sec L1, L-B); keyword types
-- (bigint, integer, boolean, interval) can't be shadowed. Case-insensitive, quoted
-- names included. Signatures are resolved to OIDs at creation, so only bodies are scanned.
create temporary table pgtap_type_re (re text) on commit drop;
insert into pgtap_type_re values
  ('"?(uuid|text|jsonb|json|timestamptz|timestamp|date|numeric|int2|int4|int8|bool|float4|float8|bytea|regclass|name|varchar)"?\M');
select is_empty(
  $$ select f.sig from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     cross join pgtap_type_re t
     where p.prosrc ~* ('(::\s*|\mas\s+)' || t.re)
        or exists (
          select 1 from regexp_matches(p.prosrc, 'declare(.*?)\mbegin\M', 'gi') as m (block)
          where m.block[1] ~* ('\m[a-z_][a-z0-9_]*\s+(constant\s+)?' || t.re)
        ) $$,
  'no M1 function body casts to or declares an unqualified uuid/text/jsonb/... type'
);

-- ===== EXECUTE matrix =====
-- proacl null would mean the default (PUBLIC may execute): every function must have an ACL.
select is_empty(
  $$ select f.sig from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     where p.proacl is null $$,
  'every M1 function has an explicit ACL (no default PUBLIC EXECUTE)'
);
select results_eq(
  $$ select f.sig,
            array_agg(case when a.grantee = 0 then 'PUBLIC' else a.grantee::regrole::text end
                      order by case when a.grantee = 0 then 'PUBLIC' else a.grantee::regrole::text end
                      collate "C")
     from pgtap_m1_functions f
     join pg_proc p on p.oid = to_regprocedure(f.sig)
     cross join lateral aclexplode(p.proacl) a
     where a.privilege_type = 'EXECUTE'
     group by f.sig
     order by f.sig collate "C" $$,
  $$ values
     ('private.admin_rerun_document(uuid,text,text)', array['postgres']),
     ('private.claim_job(text,integer)', array['po_worker', 'postgres']),
     ('private.confirm_upload(uuid,uuid,text)', array['authenticated', 'postgres']),
     ('private.documents_insert_guard()', array['postgres']),
     ('private.documents_status_guard()', array['postgres']),
     ('private.extractions_insert_guard()', array['postgres']),
     ('private.extractions_status_guard()', array['postgres']),
     ('private.jobs_attempts_guard()', array['postgres']),
     ('private.jobs_insert_guard()', array['postgres']),
     ('private.jobs_status_guard()', array['postgres']),
     ('private.llm_calls_insert_guard()', array['postgres']),
     ('private.register_document(uuid,text,text,bigint,text,integer)', array['authenticated', 'postgres']),
     ('private.user_org_ids(text[])', array['authenticated', 'postgres']) $$,
  'EXECUTE grants: authenticated on user_org_ids, register_document, confirm_upload; po_worker on claim_job; nobody else but the owner'
);
select is_empty(
  $$ select f.sig || ' -> ' || r.rolname
     from pgtap_m1_functions f
     cross join (values ('anon'), ('service_role'), ('po_api')) as r (rolname)
     where has_function_privilege(r.rolname, to_regprocedure(f.sig), 'EXECUTE') $$,
  'anon, service_role and po_api cannot execute any M1 function (directly or through a role)'
);
select results_eq(
  $$ select f.sig from pgtap_m1_functions f
     where has_function_privilege('authenticated', to_regprocedure(f.sig), 'EXECUTE')
     order by f.sig collate "C" $$,
  $$ values ('private.confirm_upload(uuid,uuid,text)'),
            ('private.register_document(uuid,text,text,bigint,text,integer)'),
            ('private.user_org_ids(text[])') $$,
  'authenticated can execute exactly user_org_ids, register_document and confirm_upload (not claim_job)'
);
select results_eq(
  $$ select f.sig from pgtap_m1_functions f
     where has_function_privilege('po_worker', to_regprocedure(f.sig), 'EXECUTE')
     order by f.sig collate "C" $$,
  $$ values ('private.claim_job(text,integer)') $$,
  'po_worker can execute exactly claim_job of the M1 functions'
);

-- `private` is not in the Data API's schemas (pytest P4); its USAGE stays as in M0.
select ok(
  has_schema_privilege('authenticated', 'private', 'USAGE')
  and not has_schema_privilege('anon', 'private', 'USAGE'),
  'private: USAGE for authenticated (policies call the helpers), none for anon'
);

-- ===== user_org_ids() behaviour =====
insert into auth.users (id, email, aud, role) values
  ('feed0000-0000-4000-8000-000000001301', 'owner1301@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001302', 'reviewer1302@pgtap.test', 'authenticated', 'authenticated'),
  ('feed0000-0000-4000-8000-000000001303', 'nobody1303@pgtap.test', 'authenticated', 'authenticated');
insert into public.organizations (id, name, slug) values
  ('feed0000-0000-4000-8000-0000000013a0', 'Hardening A', 'pgtap-hardening-a'),
  ('feed0000-0000-4000-8000-0000000013b0', 'Hardening B', 'pgtap-hardening-b');
insert into public.memberships (org_id, user_id, role) values
  ('feed0000-0000-4000-8000-0000000013a0', 'feed0000-0000-4000-8000-000000001301', 'owner'),
  ('feed0000-0000-4000-8000-0000000013a0', 'feed0000-0000-4000-8000-000000001302', 'reviewer'),
  ('feed0000-0000-4000-8000-0000000013b0', 'feed0000-0000-4000-8000-000000001301', 'owner');

set local role authenticated;
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001302","role":"authenticated"}', true);
select results_eq(
  $$ select * from private.user_org_ids() $$,
  $$ values ('feed0000-0000-4000-8000-0000000013a0'::uuid) $$,
  'user_org_ids(): a reviewer gets their one org'
);
select is_empty(
  $$ select * from private.user_org_ids(array['owner', 'admin']) $$,
  'user_org_ids(owner, admin): nothing for a reviewer'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001301","role":"authenticated"}', true);
select results_eq(
  $$ select * from private.user_org_ids(array['owner', 'admin']) order by 1 $$,
  $$ values ('feed0000-0000-4000-8000-0000000013a0'::uuid), ('feed0000-0000-4000-8000-0000000013b0'::uuid) $$,
  'user_org_ids(owner, admin): both orgs of an owner of two'
);
select set_config('request.jwt.claims', '{"sub":"feed0000-0000-4000-8000-000000001303","role":"authenticated"}', true);
select is_empty(
  $$ select * from private.user_org_ids() $$,
  'user_org_ids(): nothing for a user without a membership'
);
select set_config('request.jwt.claims', '{"role":"authenticated"}', true);
select is_empty(
  $$ select * from private.user_org_ids() $$,
  'user_org_ids(): nothing without a sub claim'
);
reset role;

select * from finish();
rollback;
