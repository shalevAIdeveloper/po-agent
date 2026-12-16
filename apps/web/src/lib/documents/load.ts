import "server-only";

import { redirect } from "next/navigation";

import { ApiError, api, type Organization } from "@/lib/api/client";
import { describeApiError, type ErrorMessage } from "@/lib/api/errors";
import { requireUser } from "@/lib/auth/session";
import { resolveOrg } from "@/lib/documents/org";

export type OrgContext =
  | { kind: "ok"; accessToken: string; org: Organization }
  | { kind: "pick"; organizations: Organization[] }
  | { kind: "not_found" }
  | { kind: "session_ended" }
  | { kind: "error"; message: ErrorMessage };

/** The signed-in user and the organization of `?org=` (M1 PR 15, Q-PR15-3). */
export async function loadOrgContext(org: string | string[] | undefined): Promise<OrgContext> {
  const user = await requireUser();
  let organizations: Organization[];
  try {
    organizations = (await api.getMe(user.accessToken)).organizations;
  } catch (error) {
    // As on /app: a 401 here is not a redirect (/login would bounce straight back).
    if (error instanceof ApiError && error.status === 401) {
      return { kind: "session_ended" };
    }
    return { kind: "error", message: describeApiError(error) };
  }
  if (organizations.length === 0) {
    redirect("/onboarding");
  }
  const choice = resolveOrg(organizations, org);
  if (choice.kind === "org") {
    return { kind: "ok", accessToken: user.accessToken, org: choice.org };
  }
  return choice;
}
