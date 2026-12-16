// @vitest-environment node
/**
 * POST /upload (M1 PR 15, plan D1): same-origin check and user before the body, the
 * body passed on as the same stream, codes only back to the browser, nothing logged.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const findUser = vi.hoisted(() => vi.fn());
const uploadDocument = vi.hoisted(() => vi.fn());

vi.mock("@/lib/auth/session", () => ({ findUser }));
vi.mock("@/lib/api/client", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api/client")>();
  return { ...actual, api: { uploadDocument } };
});

import { ApiError } from "@/lib/api/client";

import { POST, isSameOrigin } from "./route";

const ORG = "22222222-2222-4222-8222-222222222222";
const DOC = "33333333-3333-4333-8333-333333333333";
const TOKEN = "secret-access-token";

function upload({
  origin = "http://web.test",
  site = "same-origin" as string | null,
  org = ORG as string | null,
  contentType = "multipart/form-data; boundary=abc",
  extraHeaders = {} as Record<string, string>,
} = {}): { request: Request; read: () => boolean } {
  const body = new ReadableStream<Uint8Array>({
    pull(controller) {
      controller.enqueue(new TextEncoder().encode("--abc--"));
      controller.close();
    },
  });
  const headers: Record<string, string> = {
    host: "web.test",
    "content-type": contentType,
    "content-length": "7",
    cookie: "sb-access=cookie-value",
    ...extraHeaders,
  };
  if (origin !== "") headers.origin = origin;
  if (site !== null) headers["sec-fetch-site"] = site;
  const url = org === null ? "http://web.test/upload" : `http://web.test/upload?org=${org}`;
  const request = new Request(url, {
    method: "POST",
    headers,
    body,
    // @ts-expect-error Node's Request needs duplex for a stream body.
    duplex: "half",
  });
  // Read = consumed or handed to a reader (Node's Request may buffer a first chunk itself).
  return { request, read: () => request.bodyUsed || request.body?.locked === true };
}

beforeEach(() => {
  findUser.mockResolvedValue({ userId: "u", email: null, accessToken: TOKEN, recentEmailLinkSignIn: false });
  uploadDocument.mockResolvedValue({ id: DOC, duplicate: false });
});

afterEach(() => {
  vi.restoreAllMocks();
  findUser.mockReset();
  uploadDocument.mockReset();
});

describe("POST /upload: refusals before the body is read", () => {
  it.each([
    ["a cross-site fetch", { site: "cross-site" }],
    ["a same-site (other subdomain) fetch", { site: "same-site" }],
    ["another origin", { origin: "http://evil.test" }],
    ["no Origin header", { origin: "" }],
    ["a malformed Origin", { origin: "not a url" }],
    ["the opaque null Origin", { origin: "null" }],
    ["an https Origin to an http host", { origin: "https://web.test" }],
  ])("refuses %s with 403", async (_name, options) => {
    const { request, read } = upload(options);

    const response = await POST(request);

    expect(response.status).toBe(403);
    expect(await response.json()).toEqual({ error: "forbidden" });
    expect(findUser).not.toHaveBeenCalled();
    expect(uploadDocument).not.toHaveBeenCalled();
    expect(read()).toBe(false);
  });

  it("accepts a same-origin request without Sec-Fetch-Site (older browsers)", async () => {
    const response = await POST(upload({ site: null }).request);
    expect(response.status).toBe(201);
  });

  it("answers 401 when signed out, without a redirect", async () => {
    findUser.mockResolvedValue(null);
    const { request, read } = upload();

    const response = await POST(request);

    expect(response.status).toBe(401);
    expect(await response.json()).toEqual({ error: "unauthenticated" });
    expect(uploadDocument).not.toHaveBeenCalled();
    expect(read()).toBe(false);
  });

  it.each([null, "", "not-a-uuid", `${ORG}x`, "AAAAAAAA-2222-4222-8222-222222222222", `${ORG}&org=${ORG}`])(
    "refuses org %j with 400",
    async (org) => {
      const response = await POST(upload({ org }).request);
      expect(response.status).toBe(400);
      expect(await response.json()).toEqual({ error: "invalid_org" });
      expect(uploadDocument).not.toHaveBeenCalled();
    },
  );

  it.each(["application/json", "text/plain", ""])("refuses content-type %j", async (type) => {
    const response = await POST(upload({ contentType: type }).request);
    expect(response.status).toBe(400);
    expect(uploadDocument).not.toHaveBeenCalled();
  });
});

describe("POST /upload: passing the file on", () => {
  it("passes the same stream, the type, the length and the org; never the cookie", async () => {
    const { request } = upload({ extraHeaders: { "x-forwarded-for": "1.2.3.4" } });

    const response = await POST(request);

    expect(response.status).toBe(201);
    expect(await response.json()).toEqual({ id: DOC, duplicate: false });
    expect(response.headers.get("cache-control")).toBe("no-store");
    const [token, org, stream] = uploadDocument.mock.calls[0] ?? [];
    expect(token).toBe(TOKEN);
    expect(org).toBe(ORG);
    expect(stream).toEqual({
      body: request.body,
      contentType: "multipart/form-data; boundary=abc",
      contentLength: "7",
    });
    expect(stream.body).toBe(request.body);
    expect(JSON.stringify(uploadDocument.mock.calls)).not.toContain("cookie-value");
  });

  it("answers 200 for a duplicate", async () => {
    uploadDocument.mockResolvedValue({ id: DOC, duplicate: true });
    const response = await POST(upload().request);
    expect(response.status).toBe(200);
    expect(await response.json()).toEqual({ id: DOC, duplicate: true });
  });

  it("uses the forwarded host behind a proxy", () => {
    const { request } = upload({
      origin: "https://app.example.com",
      extraHeaders: { "x-forwarded-host": "app.example.com", "x-forwarded-proto": "https" },
    });
    expect(isSameOrigin(request)).toBe(true);
  });

  it("refuses an http Origin behind an https edge (scheme checked)", () => {
    const { request } = upload({
      origin: "http://app.example.com",
      extraHeaders: { "x-forwarded-host": "app.example.com", "x-forwarded-proto": "https" },
    });
    expect(isSameOrigin(request)).toBe(false);
  });
});

describe("POST /upload: API errors become codes only", () => {
  it.each([
    [413, "file_too_large", undefined],
    [415, "unsupported_type", undefined],
    [429, "daily_limit_reached", 300],
    [409, "upload_incomplete", 5],
    [503, "busy", 2],
  ])("passes %i %s on", async (status, code, retryAfterSeconds) => {
    uploadDocument.mockRejectedValue(new ApiError("http", { status, code, retryAfterSeconds }));

    const response = await POST(upload().request);

    expect(response.status).toBe(status);
    const body = { error: code, ...(retryAfterSeconds === undefined ? {} : { retryAfterSeconds }) };
    expect(await response.json()).toEqual(body);
  });

  it("gives a generic code when the API sent none", async () => {
    uploadDocument.mockRejectedValue(new ApiError("http", { status: 500 }));
    const response = await POST(upload().request);
    expect(response.status).toBe(500);
    expect(await response.json()).toEqual({ error: "http_error" });
  });

  it.each([
    [new ApiError("network"), "network"],
    [new ApiError("invalid_response", { status: 200 }), "invalid_response"],
    [new Error("boom <b>details</b>"), "network"],
  ])("answers 502 for %s", async (error, code) => {
    uploadDocument.mockRejectedValue(error);
    const response = await POST(upload().request);
    expect(response.status).toBe(502);
    expect(await response.json()).toEqual({ error: code });
  });

  it("logs nothing", async () => {
    const spies = (["log", "info", "warn", "error", "debug"] as const).map((name) =>
      vi.spyOn(console, name).mockImplementation(() => undefined),
    );
    uploadDocument.mockRejectedValue(new ApiError("http", { status: 415, code: "unsupported_type" }));

    await POST(upload().request);
    await POST(upload({ origin: "http://evil.test" }).request);

    for (const spy of spies) expect(spy).not.toHaveBeenCalled();
  });
});
