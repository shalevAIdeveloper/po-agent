// @vitest-environment node
import { unstable_doesMiddlewareMatch } from "next/experimental/testing/server";
import { describe, expect, it } from "vitest";

import { config } from "@/proxy";

// M1 PR 15 (plan D1): only exactly /upload skips the session proxy, so its body is
// never cut at 10 MB; every other path, and all of /app, stays guarded.
const matches = (path: string) =>
  unstable_doesMiddlewareMatch({ config, url: `http://web.test${path}` });

describe("proxy matcher", () => {
  it("skips exactly /upload", () => {
    expect(matches("/upload")).toBe(false);
    expect(matches("/upload?org=22222222-2222-4222-8222-222222222222")).toBe(false);
  });

  it.each([
    "/upload/x",
    "/uploads",
    "/upload.json",
    "/app/upload",
    "/app",
    "/app/documents",
    "/app/documents/33333333-3333-4333-8333-333333333333",
    "/app/export.xml",
    "/login",
    "/",
  ])("still guards %s", (path) => {
    expect(matches(path)).toBe(true);
  });

  it("still skips the liveness probe", () => {
    expect(matches("/healthz")).toBe(false);
  });
});
