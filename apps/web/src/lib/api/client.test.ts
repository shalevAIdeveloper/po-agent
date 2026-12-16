import { describe, expect, it, vi } from "vitest";

import {
  ApiError,
  UPLOAD_TIMEOUT_MS,
  createApiClient,
  parseRetryAfter,
  resolveApiUrl,
} from "@/lib/api/client";
import { describeApiError } from "@/lib/api/errors";

const ME = {
  user_id: "11111111-1111-4111-8111-111111111111",
  organizations: [
    { id: "22222222-2222-4222-8222-222222222222", name: "Acme Supply", slug: "acme", role: "owner" },
  ],
};

describe("createApiClient().getMe", () => {
  it("sends the access token as a Bearer header and parses the body", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify(ME), { status: 200 }),
    );

    const me = await createApiClient("http://api.test", fetchMock).getMe("token-abc");

    expect(me).toEqual(ME);
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(String(url)).toBe("http://api.test/me");
    expect(new Headers(init?.headers).get("authorization")).toBe("Bearer token-abc");
  });

  it("rejects an unknown role", async () => {
    const bad = { ...ME, organizations: [{ ...ME.organizations[0], role: "superuser" }] };
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify(bad)));

    await expect(createApiClient("http://api.test", fetchMock).getMe("t")).rejects.toMatchObject({
      kind: "invalid_response",
    });
  });

  it("never puts the token in the error", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(new Response("{}", { status: 401 }));

    const error = await createApiClient("http://api.test", fetchMock)
      .getMe("secret-token-xyz")
      .catch((caught: unknown) => caught);

    expect(JSON.stringify(error)).not.toContain("secret-token-xyz");
    expect(String(error)).not.toContain("secret-token-xyz");
  });
});

describe("createApiClient().createOrganization", () => {
  it("POSTs JSON with the Bearer token and parses the created org", async () => {
    const org = ME.organizations[0];
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(
      new Response(JSON.stringify(org), { status: 201 }),
    );

    const created = await createApiClient("http://api.test", fetchMock).createOrganization("tok", {
      name: "Acme Supply",
      slug: "acme",
    });

    expect(created).toEqual(org);
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(String(url)).toBe("http://api.test/orgs");
    expect(init?.method).toBe("POST");
    expect(new Headers(init?.headers).get("authorization")).toBe("Bearer tok");
    expect(new Headers(init?.headers).get("content-type")).toBe("application/json");
    expect(JSON.parse(String(init?.body))).toEqual({ name: "Acme Supply", slug: "acme" });
  });

  it("surfaces the API's error code", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(new Response(JSON.stringify({ detail: "slug_unavailable" }), { status: 409 }));

    await expect(
      createApiClient("http://api.test", fetchMock).createOrganization("t", { name: "A", slug: "acme" }),
    ).rejects.toMatchObject({ kind: "http", status: 409, code: "slug_unavailable" });
  });

  it("GETs send no body and no content-type", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(new Response(JSON.stringify(ME)));

    await createApiClient("http://api.test", fetchMock).getMe("t");

    const init = fetchMock.mock.calls[0]?.[1];
    expect(init?.method).toBe("GET");
    expect(init?.body).toBeUndefined();
    expect(new Headers(init?.headers).has("content-type")).toBe(false);
  });
});

describe("parseRetryAfter", () => {
  it.each([
    ["2", 2],
    [" 10 ", 10],
    ["0", 0],
    ["99999", 300],
    [null, undefined],
    ["", undefined],
    ["-1", undefined],
    ["1.5", undefined],
    ["Wed, 21 Oct 2026 07:28:00 GMT", undefined],
  ])("%j → %j", (value, expected) => {
    expect(parseRetryAfter(value)).toBe(expected);
  });
});

describe("describeApiError", () => {
  it.each([
    [new ApiError("network"), "Can't reach PO Agent"],
    [new ApiError("invalid_response", { status: 200 }), "Unexpected response"],
    [new ApiError("http", { status: 503, code: "busy", retryAfterSeconds: 2 }), "The service is busy"],
    [new ApiError("http", { status: 503 }), "Sign-in is temporarily unavailable"],
    [new ApiError("http", { status: 401 }), "Your session has ended"],
    [new ApiError("http", { status: 403 }), "Not allowed"],
    [new ApiError("http", { status: 404 }), "Not found"],
    [new ApiError("http", { status: 500 }), "Something went wrong"],
    [new Error("boom"), "Something went wrong"],
  ])("%s → %s", (error, title) => {
    expect(describeApiError(error).title).toBe(title);
  });

  it("uses Retry-After in the busy message", () => {
    const busy = new ApiError("http", { status: 503, code: "busy", retryAfterSeconds: 2 });
    expect(describeApiError(busy).description).toBe("Try again in 2 seconds.");
    const one = new ApiError("http", { status: 503, code: "busy", retryAfterSeconds: 1 });
    expect(describeApiError(one).description).toBe("Try again in 1 second.");
  });
});

const BASE_URL = "http://api.test";

function jsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

describe("resolveApiUrl", () => {
  it.each([
    ["http://api.test", "/health", "http://api.test/health"],
    ["http://api.test/", "/health", "http://api.test/health"],
    ["https://h.test/api", "/health", "https://h.test/api/health"],
    ["https://h.test/api/", "health", "https://h.test/api/health"],
  ])("%s + %s → %s", (base, path, expected) => {
    expect(resolveApiUrl(base, path).toString()).toBe(expected);
  });
});

describe("createApiClient().getHealth", () => {
  it("returns parsed health and calls /health", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse({ status: "ok" }));

    const health = await createApiClient(BASE_URL, fetchMock).getHealth();

    expect(health).toEqual({ status: "ok" });
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(String(url)).toBe("http://api.test/health");
    expect(init?.cache).toBe("no-store");
    expect(new Headers(init?.headers).get("accept")).toBe("application/json");
    expect(init?.signal).toBeInstanceOf(AbortSignal);
  });

  it("keeps a path prefix in the base URL", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse({ status: "ok" }));

    await createApiClient("http://api.test/v1", fetchMock).getHealth();

    expect(String(fetchMock.mock.calls[0]?.[0])).toBe("http://api.test/v1/health");
  });

  it("throws a network error when fetch rejects", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockRejectedValue(new TypeError("fetch failed"));

    await expect(createApiClient(BASE_URL, fetchMock).getHealth()).rejects.toMatchObject({
      kind: "network",
    });
  });

  it("treats a timeout as a network error", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockRejectedValue(new DOMException("The operation timed out.", "TimeoutError"));

    await expect(createApiClient(BASE_URL, fetchMock).getHealth()).rejects.toMatchObject({
      kind: "network",
    });
  });

  it("throws an http error with the status, without the body", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(jsonResponse({ detail: "customer ACME 123 Main St" }, 503));

    const error = await createApiClient(BASE_URL, fetchMock)
      .getHealth()
      .catch((caught: unknown) => caught);

    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ kind: "http", status: 503 });
    expect(String(error)).not.toContain("ACME");
  });

  it("rejects a response with an unexpected shape", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse({ status: "maybe" }));

    await expect(createApiClient(BASE_URL, fetchMock).getHealth()).rejects.toMatchObject({
      kind: "invalid_response",
    });
  });

  it("keeps a code-like detail and Retry-After, never free text", async () => {
    const busy = new Response(JSON.stringify({ detail: "busy" }), {
      status: 503,
      headers: { "content-type": "application/json", "retry-after": "2" },
    });
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(busy);

    await expect(createApiClient(BASE_URL, fetchMock).getHealth()).rejects.toMatchObject({
      kind: "http",
      status: 503,
      code: "busy",
      retryAfterSeconds: 2,
    });
  });

  it.each([
    [{ detail: "Not authenticated" }],
    [{ detail: "customer ACME 123 Main St" }],
    [{ detail: [{ loc: ["body"], msg: "x" }] }],
    ["not json"],
  ])("drops a non-code error body %j", async (body) => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(new Response(typeof body === "string" ? body : JSON.stringify(body), { status: 400 }));

    const error = await createApiClient(BASE_URL, fetchMock)
      .getHealth()
      .catch((caught: unknown) => caught);

    expect(error).toMatchObject({ kind: "http", status: 400, code: undefined });
  });

  it("rejects a non-JSON response", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(new Response("<html>gateway</html>", { status: 200 }));

    await expect(createApiClient(BASE_URL, fetchMock).getHealth()).rejects.toMatchObject({
      kind: "invalid_response",
    });
  });
});

// ===== M1 PR 15: documents (plan D2) =====
const ORG = "22222222-2222-4222-8222-222222222222";
const DOC_ID = "33333333-3333-4333-8333-333333333333";
const DOCUMENT = {
  id: DOC_ID,
  status: "extracted",
  error_code: null,
  error_message: null,
  mime: "application/pdf",
  size_bytes: 1234,
  original_filename: "po <b>1</b>.pdf",
  page_count: 1,
  source: "upload",
  received_at: "2026-12-16T10:00:00.123456Z",
  created_at: "2026-12-16T10:00:00.123456Z",
  updated_at: "2026-12-16T10:00:01+00:00",
};
const PARSED = {
  schema_version: "po_extraction.v1",
  document_type: "purchase_order",
  header: {
    customer_name: "Acme",
    customer_po_number: "PO-1",
    po_date_raw: null,
    po_date: null,
    requested_ship_date_raw: null,
    requested_ship_date: null,
    ship_to: null,
    bill_to: null,
    order_total: "10.50",
    currency: "USD",
    payment_terms: null,
    notes: null,
  },
  header_confidence: 0.9,
  lines: [
    {
      raw_text: "1 WID-1 Widget 2 EA 5.25",
      line_no: 1,
      line_type: "product",
      customer_part_number: "WID-1",
      vendor_part_number: null,
      description: "Widget",
      qty: "2",
      uom: "EA",
      unit_price: "5.25",
      price_per: null,
      extended_price: null,
      page: 1,
      confidence: 0.8,
    },
  ],
};
const EXTRACTION = {
  id: "44444444-4444-4444-8444-444444444444",
  status: "succeeded",
  error_code: null,
  error_message: null,
  schema_version: "po_extraction.v1",
  prompt_version: "extract_po/v2",
  model: "claude-sonnet-5-5",
  parsed: PARSED,
  warnings: [{ code: "ungrounded", path: "lines.0.qty", details: { texts: ["secret cell"] } }],
  sources: [{ path: "header.customer_name", sheet: "S", cell: "A1" }],
  grounding_checked: true,
  created_at: "2026-12-16T10:00:00Z",
  finished_at: "2026-12-16T10:00:02Z",
};

describe("createApiClient() documents", () => {
  it("lists documents for the org with X-Org-Id and the token", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse({ documents: [DOCUMENT] }));

    const list = await createApiClient("http://api.test", fetchMock).listDocuments("tok", ORG);

    expect(list.documents[0]?.original_filename).toBe("po <b>1</b>.pdf");
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(String(url)).toBe("http://api.test/documents");
    const headers = new Headers(init?.headers);
    expect(headers.get("x-org-id")).toBe(ORG);
    expect(headers.get("authorization")).toBe("Bearer tok");
    expect(init?.body).toBeUndefined();
    // A redirect would resend the token elsewhere: refused, never followed.
    expect(init?.redirect).toBe("error");
  });

  it("gets one document, path-encoding the id", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse(DOCUMENT));

    await createApiClient("http://api.test", fetchMock).getDocument("tok", ORG, "a/../b");

    expect(String(fetchMock.mock.calls[0]?.[0])).toBe("http://api.test/documents/a%2F..%2Fb");
  });

  it("rejects an unknown status", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(jsonResponse({ ...DOCUMENT, status: "approved" }));

    await expect(
      createApiClient("http://api.test", fetchMock).getDocument("t", ORG, DOC_ID),
    ).rejects.toMatchObject({ kind: "invalid_response" });
  });

  it("keeps only the fields the JSON view shows", async () => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse(EXTRACTION));

    const extraction = await createApiClient("http://api.test", fetchMock).getExtraction(
      "t",
      ORG,
      DOC_ID,
    );

    expect(String(fetchMock.mock.calls[0]?.[0])).toBe(
      `http://api.test/documents/${DOC_ID}/extraction`,
    );
    expect(Object.keys(extraction).sort()).toEqual(
      ["error_code", "error_message", "grounding_checked", "id", "parsed", "status", "warnings"].sort(),
    );
    expect(extraction.warnings).toEqual([{ code: "ungrounded", path: "lines.0.qty" }]);
    expect(JSON.stringify(extraction)).not.toContain("secret cell");
    expect(extraction.parsed).toEqual(PARSED);
  });

  it.each([
    ["an extra field in parsed", { ...PARSED, approve: true }],
    ["a float price", { ...PARSED, header: { ...PARSED.header, order_total: 10.5 } }],
    ["another schema version", { ...PARSED, schema_version: "po_extraction.v2" }],
  ])("rejects %s", async (_name, parsed) => {
    const fetchMock = vi.fn<typeof fetch>().mockResolvedValue(jsonResponse({ ...EXTRACTION, parsed }));

    await expect(
      createApiClient("http://api.test", fetchMock).getExtraction("t", ORG, DOC_ID),
    ).rejects.toMatchObject({ kind: "invalid_response" });
  });

  it("streams an upload unbuffered with its own timeout and returns id + duplicate", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(jsonResponse({ ...DOCUMENT, status: "received", duplicate: true }, 200));
    const timeout = vi.spyOn(AbortSignal, "timeout");
    const body = new ReadableStream<Uint8Array>();

    const result = await createApiClient("http://api.test", fetchMock).uploadDocument("tok", ORG, {
      body,
      contentType: "multipart/form-data; boundary=x",
      contentLength: "999",
    });

    expect(result).toEqual({ id: DOC_ID, duplicate: true });
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(String(url)).toBe("http://api.test/documents");
    expect(init?.method).toBe("POST");
    expect(init?.body).toBe(body);
    expect((init as { duplex?: string }).duplex).toBe("half");
    const headers = new Headers(init?.headers);
    expect(headers.get("content-type")).toBe("multipart/form-data; boundary=x");
    expect(headers.get("content-length")).toBe("999");
    expect(headers.get("x-org-id")).toBe(ORG);
    expect(timeout).toHaveBeenCalledWith(UPLOAD_TIMEOUT_MS);
    timeout.mockRestore();
  });

  it("does not retry a failed upload and keeps only the code", async () => {
    const fetchMock = vi
      .fn<typeof fetch>()
      .mockResolvedValue(
        new Response(JSON.stringify({ detail: "daily_limit_reached" }), {
          status: 429,
          headers: { "retry-after": "3600" },
        }),
      );

    await expect(
      createApiClient("http://api.test", fetchMock).uploadDocument("t", ORG, {
        body: new ReadableStream<Uint8Array>(),
        contentType: "multipart/form-data; boundary=x",
      }),
    ).rejects.toMatchObject({ kind: "http", status: 429, code: "daily_limit_reached" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    // The upload itself never follows a redirect (`qa` T10 C2).
    expect(fetchMock.mock.calls[0]?.[1]?.redirect).toBe("error");
  });
});
