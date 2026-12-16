import { ApiError, api } from "@/lib/api/client";
import { findUser } from "@/lib/auth/session";

/**
 * POST /upload?org=<uuid>: the browser's file goes on to the API's POST /documents as
 * a stream, never buffered here (M1 PR 15, plan D1, ADR 0018).
 *
 * Outside the proxy on purpose: the proxy buffers request bodies and passes on only
 * the first 10 MB (`proxyClientMaxBodySize`), which would cut every larger PO short.
 * So this handler is its own boundary: a same-origin check before anything else, then
 * the signed-in user, then the org id as a UUID. The access token stays on the server
 * (ADR 0007). Nothing about the file is logged, and the API's body text is never
 * passed on: only `{ id, duplicate }` or `{ error: code }`.
 */

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const MULTIPART = /^multipart\/form-data;\s*boundary=/i;

export type UploadReply =
  | { id: string; duplicate: boolean }
  | { error: string; retryAfterSeconds?: number };

function reply(body: UploadReply, status: number): Response {
  return Response.json(body, { status, headers: { "cache-control": "no-store" } });
}

/** Same origin only: the browser's own Origin against the host it posted to. */
export function isSameOrigin(request: Request): boolean {
  const site = request.headers.get("sec-fetch-site");
  if (site !== null && site !== "same-origin") {
    return false;
  }
  const origin = request.headers.get("origin");
  if (origin === null) {
    return false;
  }
  const host = request.headers.get("x-forwarded-host") ?? request.headers.get("host");
  const proto =
    request.headers.get("x-forwarded-proto")?.split(",")[0]?.trim() ??
    new URL(request.url).protocol.replace(/:$/, "");
  let parsed: URL;
  try {
    parsed = new URL(origin);
  } catch {
    return false;
  }
  // Scheme too (`sec` L-2): an http page on the same host is another origin.
  return (
    host !== null &&
    parsed.host === host.split(",")[0]?.trim() &&
    parsed.protocol === `${proto}:`
  );
}

export async function POST(request: Request): Promise<Response> {
  // Nothing is read from the body before these checks.
  if (!isSameOrigin(request)) {
    return reply({ error: "forbidden" }, 403);
  }
  const user = await findUser();
  if (user === null) {
    return reply({ error: "unauthenticated" }, 401);
  }
  const orgs = new URL(request.url).searchParams.getAll("org");
  const orgId = orgs.length === 1 ? (orgs[0] ?? "") : "";
  if (!UUID.test(orgId)) {
    return reply({ error: "invalid_org" }, 400);
  }
  const contentType = request.headers.get("content-type") ?? "";
  if (!MULTIPART.test(contentType) || request.body === null) {
    return reply({ error: "invalid_request" }, 400);
  }
  const contentLength = request.headers.get("content-length") ?? undefined;

  try {
    const { id, duplicate } = await api.uploadDocument(user.accessToken, orgId, {
      body: request.body,
      contentType,
      contentLength,
    });
    return reply({ id, duplicate }, duplicate ? 200 : 201);
  } catch (error) {
    if (error instanceof ApiError && error.kind === "http" && error.status !== undefined) {
      const body: UploadReply = { error: error.code ?? "http_error" };
      if (error.retryAfterSeconds !== undefined) {
        body.retryAfterSeconds = error.retryAfterSeconds;
      }
      return reply(body, error.status);
    }
    const kind = error instanceof ApiError ? error.kind : "network";
    return reply({ error: kind }, 502);
  }
}
