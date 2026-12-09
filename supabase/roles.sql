-- LOCAL DEVELOPMENT ONLY. Applied by the Supabase CLI before migrations.
-- Well-known local password, like postgres:postgres. Hosted projects set the
-- po_api password out of band (0.5b); never reuse this value anywhere else.
create role po_api login noinherit nosuperuser nocreatedb nocreaterole nobypassrls noreplication
  password 'po_api_local_only';
-- Same for the worker's role (ADR 0013, M1 PR 11); hosted sets it with
-- `set_api_role_password --role po_worker` (16b). Local only, never reuse.
create role po_worker login noinherit nosuperuser nocreatedb nocreaterole nobypassrls noreplication
  password 'po_worker_local_only';
