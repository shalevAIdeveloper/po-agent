import { describe, expect, it } from "vitest";

import type { Organization } from "@/lib/api/client";
import { documentPath, documentsPath, resolveOrg } from "@/lib/documents/org";

const A: Organization = { id: "22222222-2222-4222-8222-222222222222", name: "Acme", slug: "acme", role: "owner" };
const B: Organization = { id: "aaaaaaaa-2222-4222-8222-222222222222", name: "Beta", slug: "beta", role: "reviewer" };

describe("resolveOrg", () => {
  it("defaults to the only organization", () => {
    expect(resolveOrg([A], undefined)).toEqual({ kind: "org", org: A });
  });

  it("asks to pick when there are several and none is given", () => {
    expect(resolveOrg([A, B], undefined)).toEqual({ kind: "pick", organizations: [A, B] });
  });

  it("uses the given member organization", () => {
    expect(resolveOrg([A, B], B.id)).toEqual({ kind: "org", org: B });
  });

  it.each([
    ["a foreign UUID", "bbbbbbbb-2222-4222-8222-222222222222"],
    ["not a UUID", "acme"],
    ["an upper-case UUID", B.id.toUpperCase()],
    ["a repeated parameter", [A.id, B.id]],
    ["an empty value", ""],
  ])("treats %s as not found", (_name, org) => {
    expect(resolveOrg([A, B], org)).toEqual({ kind: "not_found" });
  });

  it("finds nothing for a user without organizations", () => {
    expect(resolveOrg([], undefined)).toEqual({ kind: "not_found" });
  });
});

describe("paths", () => {
  it("builds the list and document paths", () => {
    expect(documentsPath(A.id)).toBe(`/app/documents?org=${A.id}`);
    expect(documentPath(A.id, "d1")).toBe(`/app/documents/d1?org=${A.id}`);
    expect(documentPath(A.id, "d1", true)).toBe(`/app/documents/d1?org=${A.id}&duplicate=1`);
  });
});
