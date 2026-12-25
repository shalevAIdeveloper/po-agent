import { z } from "zod";

import {
  type DocumentList,
  type DocumentView,
  type ExtractionResult,
  type UploadResult,
  documentListSchema,
  documentSchema,
  extractionSchema,
  uploadResponseSchema,
} from "@/lib/api/document-schemas";
import type { components } from "@/lib/api/schema";
import { env } from "@/lib/env";

type Schemas = components["schemas"];

// Types come from the API's OpenAPI schema (`pnpm gen:api`, ADR 0006). The Zod
// schemas validate responses at runtime; `satisfies` makes them fail to compile
// if they drift from the generated types.
const healthSchema = z.object({
  status: z.literal("ok"),
}) satisfies z.ZodType<Schemas["HealthResponse"]>;

const organizationSchema = z.object({
  id: z.uuid(),
  name: z.string(),
  slug: z.string(),
  role: z.enum(["owner", "admin", "reviewer"]),
}) satisfies z.ZodType<Schemas["Organization"]>;

const meSchema = z.object({
  user_id: z.uuid(),
  organizations: z.array(organizationSchema),
}) satisfies z.ZodType<Schemas["MeResponse"]>;

// The API's documented error body (A5). Only `detail` strings that look like a
// stable code are kept; free text is dropped so it can never reach the UI or logs.
const errorBodySchema = z.object({
  detail: z.string(),
}) satisfies z.ZodType<Schemas["ErrorResponse"]>;
const ERROR_CODE = /^[a-z][a-z0-9_]{0,63}$/;

export type Health = Schemas["HealthResponse"];
export type Organization = Schemas["Organization"];
export type Me = Schemas["MeResponse"];

export type ApiErrorKind = "network" | "http" | "invalid_response";

type ApiErrorDetails = {
  status?: number;
  /** Stable machine code from the API (e.g. `busy`, `slug_unavailable`), if any. */
  code?: string;
  /** From `Retry-After` on 503 `busy`, in seconds. */
  retryAfterSeconds?: number;
};

/** Never carries response bodies: they may contain customer data. */
export class ApiError extends Error {
  readonly status?: number;
  readonly code?: string;
  readonly retryAfterSeconds?: number;

  constructor(
    readonly kind: ApiErrorKind,
    details: ApiErrorDetails = {},
  ) {
    const { status } = details;
    super(status === undefined ? `API ${kind} error` : `API ${kind} error (${status})`);
    this.name = "ApiError";
    this.status = status;
    this.code = details.code;
    this.retryAfterSeconds = details.retryAfterSeconds;
  }
}

const DEFAULT_TIMEOUT_MS = 5_000;
// The API's body deadline is 120 s; then Storage and confirm (PR 15 plan D1).
export const UPLOAD_TIMEOUT_MS = 150_000;
const MAX_RETRY_AFTER_SECONDS = 300;

type Fetch = typeof fetch;

/** Joins without dropping a base path: ("https://h/api", "/health") → https://h/api/health. */
export function resolveApiUrl(baseUrl: string, path: string): URL {
  const base = baseUrl.endsWith("/") ? baseUrl : `${baseUrl}/`;
  return new URL(path.replace(/^\/+/, ""), base);
}

/** Retry-After as delta-seconds only (the API never sends an HTTP date). */
export function parseRetryAfter(value: string | null): number | undefined {
  if (value === null || !/^\d{1,6}$/.test(value.trim())) {
    return undefined;
  }
  return Math.min(Number(value.trim()), MAX_RETRY_AFTER_SECONDS);
}

async function errorFromResponse(response: Response): Promise<ApiError> {
  let code: string | undefined;
  try {
    const parsed = errorBodySchema.safeParse(await response.json());
    if (parsed.success && ERROR_CODE.test(parsed.data.detail)) {
      code = parsed.data.detail;
    }
  } catch {
    // Non-JSON error body (e.g. a proxy page): status alone is enough.
  }
  return new ApiError("http", {
    status: response.status,
    code,
    retryAfterSeconds: parseRetryAfter(response.headers.get("retry-after")),
  });
}

type RequestOptions = {
  /** Supabase access token; sent as a Bearer token, never logged. */
  accessToken?: string;
  method?: "GET" | "POST" | "PATCH";
  /** Sent as JSON. */
  body?: unknown;
  /** The organization the call is for (`X-Org-Id`); the API checks membership. */
  orgId?: string;
  /** A request body passed through as a stream, never buffered (uploads). */
  stream?: StreamBody;
  timeoutMs?: number;
};

export type StreamBody = {
  body: ReadableStream<Uint8Array>;
  contentType: string;
  /** Forwarded so the API can refuse an oversized file before reading it. */
  contentLength?: string;
};

export type OrganizationCreate = Schemas["OrganizationCreate"];

export function createApiClient(baseUrl: string, fetchImpl: Fetch = fetch) {
  async function request<T>(
    path: string,
    schema: z.ZodType<T>,
    {
      accessToken,
      method = "GET",
      body: requestBody,
      orgId,
      stream,
      timeoutMs = DEFAULT_TIMEOUT_MS,
    }: RequestOptions = {},
  ): Promise<T> {
    const headers: Record<string, string> = { accept: "application/json" };
    if (accessToken !== undefined) {
      headers.authorization = `Bearer ${accessToken}`;
    }
    if (orgId !== undefined) {
      headers["x-org-id"] = orgId;
    }
    let body: BodyInit | undefined;
    if (stream !== undefined) {
      headers["content-type"] = stream.contentType;
      if (stream.contentLength !== undefined) {
        headers["content-length"] = stream.contentLength;
      }
      body = stream.body;
    } else if (requestBody !== undefined) {
      headers["content-type"] = "application/json";
      body = JSON.stringify(requestBody);
    }

    let response: Response;
    try {
      const init: RequestInit & { duplex?: "half" } = {
        method,
        headers,
        body,
        cache: "no-store",
        // The API never redirects; a redirect would resend the token elsewhere (`sec` Info).
        redirect: "error",
        signal: AbortSignal.timeout(timeoutMs),
      };
      if (stream !== undefined) {
        // Node's fetch streams a ReadableStream body only in half-duplex mode.
        init.duplex = "half";
      }
      response = await fetchImpl(resolveApiUrl(baseUrl, path), init);
    } catch {
      throw new ApiError("network");
    }

    if (!response.ok) {
      throw await errorFromResponse(response);
    }

    let responseBody: unknown;
    try {
      responseBody = await response.json();
    } catch {
      throw new ApiError("invalid_response", { status: response.status });
    }

    const parsed = schema.safeParse(responseBody);
    if (!parsed.success) {
      throw new ApiError("invalid_response", { status: response.status });
    }
    return parsed.data;
  }

  return {
    getHealth: () => request("/health", healthSchema),
    getMe: (accessToken: string) => request("/me", meSchema, { accessToken }),
    // Not retried: a timeout after the API committed would otherwise create a second org.
    createOrganization: (accessToken: string, body: OrganizationCreate) =>
      request("/orgs", organizationSchema, { accessToken, method: "POST", body }),
    listDocuments: (accessToken: string, orgId: string): Promise<DocumentList> =>
      request("/documents", documentListSchema, { accessToken, orgId }),
    getDocument: (accessToken: string, orgId: string, id: string): Promise<DocumentView> =>
      request(`/documents/${encodeURIComponent(id)}`, documentSchema, { accessToken, orgId }),
    getExtraction: (accessToken: string, orgId: string, id: string): Promise<ExtractionResult> =>
      request(`/documents/${encodeURIComponent(id)}/extraction`, extractionSchema, {
        accessToken,
        orgId,
      }),
    // Server-only (the /upload Route Handler). Not retried here: the caller decides, and
    // a resend of the same file deduplicates by SHA-256 (PR 13).
    uploadDocument: async (
      accessToken: string,
      orgId: string,
      stream: StreamBody,
    ): Promise<UploadResult> => {
      const { id, duplicate } = await request("/documents", uploadResponseSchema, {
        accessToken,
        orgId,
        method: "POST",
        stream,
        timeoutMs: UPLOAD_TIMEOUT_MS,
      });
      return { id, duplicate };
    },
  };
}

export type ApiClient = ReturnType<typeof createApiClient>;

export const api: ApiClient = createApiClient(env.NEXT_PUBLIC_API_URL);
