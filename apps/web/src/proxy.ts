import type { NextRequest } from "next/server";

import { updateSession } from "@/lib/supabase/proxy";

export async function proxy(request: NextRequest) {
  return updateSession(request);
}

export const config = {
  matcher: [
    // Everything except Next internals, static files, the /healthz liveness probe and
    // exactly /upload. Server Actions are POSTs to their page's route, so they stay
    // covered (they verify the user themselves too).
    // /upload (M1 PR 15, ADR 0018): the proxy buffers a request body and passes on only
    // its first 10 MB (`proxyClientMaxBodySize`), which would cut a PO upload short. The
    // route checks the origin and the user itself; it must never move under /app.
    "/((?!_next/static|_next/image|favicon.ico|healthz$|upload$|.*\\.(?:svg|png|jpg|jpeg|gif|webp|ico|txt|xml)$).*)",
    // Everything under /app, even paths with a file extension (e.g. a future export.xml
    // Route Handler), always gets the session refresh and the guard.
    "/app/:path*",
    "/onboarding/:path*",
    "/set-password/:path*",
  ],
};
