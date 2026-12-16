# 0018 — Web upload path: a Route Handler outside the proxy, streaming to the API

## Context
M1 PR 15 adds the first web page that uploads a purchase order (owner decision Q14: upload, status and a read-only JSON view; M3 replaces the design). The API already does the whole upload in one request: `POST /documents` registers, uploads to Storage with the caller's JWT, reads back the SHA-256 and confirms (PR 13, ADR 0014). Files are up to 20 MiB (SPEC §10).

Three ways to get a file from the browser to that endpoint were considered (plan `docs/plans/m1-pr15.md`, Q-PR15-1/2, approved by the owner 2026-12-16):
- **The browser calls the API directly.** The access token would have to reach browser JavaScript. ADR 0007 keeps it on the server ("the access token never reaches a Client Component"). Rejected.
- **A Server Action.** Its body limit is 1 MB by default (`serverActions.bodySizeLimit`), and the action receives the whole body. Rejected.
- **A Route Handler that streams the body on to the API.** Chosen.

Finding F1 (Next 16.4.5): when the proxy (`src/proxy.ts`, formerly middleware) runs for a request, Next buffers the request body up to `proxyClientMaxBodySize` (10 MB by default) and passes on only that much, without failing. Our matcher covers every path and always `/app/**`. A route there would cut any file over 10 MB short, and the API would answer 422 `invalid_request`. Raising the limit to about 21 MB would let any request, signed in or not, make the web server buffer 21 MB before any check.

## Decision
- **`POST /upload?org=<uuid>`** is a Route Handler at exactly `/upload`, excluded from the proxy matcher (`healthz$|upload$` in the negative lookahead). It must never move under `/app`. A unit test using Next's matcher utility pins that only `/upload` is excluded and every `/app/**` path stays guarded.
- **The handler is its own boundary,** in this order, before the body is read:
  1. same origin: `Sec-Fetch-Site`, when sent, must be `same-origin`, and `Origin` must be present, with a host equal to the request's `x-forwarded-host` (Railway's edge) or `host`, and a scheme equal to `x-forwarded-proto` or the request URL's (`sec` L-2), otherwise 403;
  2. the signed-in user: `findUser()` (the verification of `requireUser()` without the redirect), otherwise 401;
  3. exactly one `org` value, a lower-case UUID, otherwise 400;
  4. a `multipart/form-data` body, otherwise 400.
- **Streaming:** `request.body` goes to the API as the same `ReadableStream` (`duplex: "half"`), with only `content-type`, `content-length`, `authorization` and `X-Org-Id`. No cookie goes to the API. The web server holds one chunk at a time. The API enforces every limit (size, single part, type by bytes, deadlines, slots). The request has its own 150 s timeout and is never retried by the server.
- **Replies are codes only:** `{ id, duplicate }`, or `{ error: code, retryAfterSeconds? }` with the API's status (502 for network or unreadable answers). The API's body text is never passed on, and nothing about the file is logged.
- **The browser** refuses a file over 20 MiB before sending. It retries once, only for `upload_incomplete` and `busy`, after `Retry-After` capped at 5 s. That is safe because the same file deduplicates and resumes by SHA-256 (PR 13).
- The token, the secret key and the service-role key never reach the browser. The API uploads to Storage with the caller's JWT and the publishable key (PR 13).

## Consequences
- Large files work end to end. The CI e2e uploads a 12 MB file, which proves the body arrives whole (a truncated multipart would be `invalid_request`).
- A cookie-authenticated Route Handler gets no built-in origin check (Server Actions have one), so the check above is the CSRF defence. SameSite=Lax cookies are a second layer, not the only one.
- **Two network hops for every upload** (browser → web → API), so Railway egress doubles. That is acceptable for M1. Uploading straight to Storage with a signed URL would need a new ADR (M3-SIGNED-URLS covers the read side).
- The remaining 10 MB proxy buffer on every other route is unchanged. Lowering it is a separate hardening question.
- `proxyClientMaxBodySize` is an experimental Next behaviour. A Next upgrade must keep the matcher test and the 12 MB e2e green.
- ADR 0007 points here for the upload path.
