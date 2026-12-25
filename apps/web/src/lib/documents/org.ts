import type { Organization } from "@/lib/api/client";

// M1 PR 15 (Q-PR15-3): the documents pages take the organization from `?org=<uuid>`.
// The web has no active-org setting yet (ADR 0007); M3 replaces this with a switcher.

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

export type OrgChoice =
  | { kind: "org"; org: Organization }
  | { kind: "pick"; organizations: Organization[] }
  | { kind: "not_found" };

/** `org` as Next gives it: absent, one value, or repeated. */
export function resolveOrg(
  organizations: Organization[],
  org: string | string[] | undefined,
): OrgChoice {
  if (org === undefined) {
    if (organizations.length === 1 && organizations[0]) {
      return { kind: "org", org: organizations[0] };
    }
    return organizations.length > 1 ? { kind: "pick", organizations } : { kind: "not_found" };
  }
  if (typeof org !== "string" || !UUID.test(org)) {
    return { kind: "not_found" };
  }
  const found = organizations.find((candidate) => candidate.id === org);
  return found ? { kind: "org", org: found } : { kind: "not_found" };
}

export function documentsPath(orgId: string): string {
  return `/app/documents?org=${encodeURIComponent(orgId)}`;
}

export function documentPath(orgId: string, documentId: string, duplicate = false): string {
  const base = `/app/documents/${encodeURIComponent(documentId)}?org=${encodeURIComponent(orgId)}`;
  return duplicate ? `${base}&duplicate=1` : base;
}
