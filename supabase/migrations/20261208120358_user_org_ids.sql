-- M1 PR 10 (ADR 0014 "Who reads and writes what", closes D3's helper part):
-- the caller's org ids, optionally only those where the caller holds one of p_roles.
--
-- Every new policy for `authenticated` uses `org_id in (select private.user_org_ids(...))`,
-- evaluated once per statement instead of once per row. SECURITY DEFINER so a policy can
-- read memberships without recursing into memberships' own policy; owner `postgres`
-- (BYPASSRLS). Empty search_path and schema-qualified names (ADR 0004).
create function private.user_org_ids(p_roles text[] default null)
returns setof uuid
language sql
stable
security definer
set search_path = ''
as $$
  select m.org_id
  from public.memberships m
  where m.user_id = (select auth.uid())
    and (p_roles is null or m.role = any (p_roles));
$$;

revoke all on function private.user_org_ids(text[])
  from public, anon, authenticated, service_role, po_api;
grant execute on function private.user_org_ids(text[]) to authenticated;
