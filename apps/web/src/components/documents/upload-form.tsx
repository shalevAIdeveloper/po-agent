"use client";

import { useRouter } from "next/navigation";
import { type FormEvent, useEffect, useId, useRef, useState } from "react";

import { PendingStatus } from "@/components/forms/form-feedback";
import { Button } from "@/components/ui/button";
import { uploadMessage } from "@/lib/documents/messages";
import { documentPath } from "@/lib/documents/org";

// M1 PR 15 (plan D1, Q-PR15-9, Q-PR15-12). The browser posts the file to /upload, which
// streams it on to the API with the session's token (the token never reaches here).

/** The API's cap (SPEC §10): refused here before sending, decided again by the API. */
export const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;
/** One automatic retry, only for these, after Retry-After capped at this. */
const RETRY_CODES = new Set(["upload_incomplete", "busy"]);
const MAX_RETRY_WAIT_SECONDS = 5;
const ACCEPT = ".pdf,.png,.jpg,.jpeg,.xlsx,.csv,.eml";

type Reply = { id?: unknown; duplicate?: unknown; error?: unknown; retryAfterSeconds?: unknown };
type Outcome = { ok: true; id: string; duplicate: boolean } | { ok: false; code: string; wait?: number };

async function send(orgId: string, form: FormData): Promise<Outcome> {
  let response: Response;
  try {
    response = await fetch(`/upload?org=${encodeURIComponent(orgId)}`, {
      method: "POST",
      body: form,
      credentials: "same-origin",
    });
  } catch {
    return { ok: false, code: "network" };
  }
  let reply: Reply;
  try {
    reply = (await response.json()) as Reply;
  } catch {
    return { ok: false, code: "invalid_response" };
  }
  if (response.ok && typeof reply.id === "string" && typeof reply.duplicate === "boolean") {
    return { ok: true, id: reply.id, duplicate: reply.duplicate };
  }
  const code = typeof reply.error === "string" ? reply.error : "invalid_response";
  const wait = typeof reply.retryAfterSeconds === "number" ? reply.retryAfterSeconds : undefined;
  return { ok: false, code, wait };
}

function sleep(seconds: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, seconds * 1000));
}

export function UploadForm({ orgId }: { orgId: string }) {
  const router = useRouter();
  const inputId = useId();
  const hintId = useId();
  const errorId = useId();
  const errorRef = useRef<HTMLParagraphElement>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<{ message: string; attempt: number } | null>(null);

  useEffect(() => {
    if (error) errorRef.current?.focus();
  }, [error]);

  function fail(message: string) {
    setError((previous) => ({ message, attempt: (previous?.attempt ?? 0) + 1 }));
  }

  async function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const input = event.currentTarget.elements.namedItem("file");
    const file = input instanceof HTMLInputElement ? input.files?.[0] : undefined;
    if (file === undefined) {
      fail("Choose a file to upload.");
      return;
    }
    if (file.size === 0) {
      fail(uploadMessage("empty_file"));
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      fail(uploadMessage("file_too_large"));
      return;
    }
    const body = new FormData();
    body.append("file", file, file.name);

    setPending(true);
    setError(null);
    let outcome = await send(orgId, body);
    if (!outcome.ok && RETRY_CODES.has(outcome.code)) {
      // Safe: the same file deduplicates and resumes by its SHA-256 (PR 13).
      await sleep(Math.min(Math.max(outcome.wait ?? 1, 0), MAX_RETRY_WAIT_SECONDS));
      outcome = await send(orgId, body);
    }
    if (outcome.ok) {
      router.push(documentPath(orgId, outcome.id, outcome.duplicate));
      return;
    }
    setPending(false);
    fail(uploadMessage(outcome.code));
  }

  return (
    <>
    <form onSubmit={onSubmit} aria-busy={pending} className="flex flex-col gap-3" noValidate>
      <div className="flex flex-col gap-1">
        <label htmlFor={inputId} className="text-sm font-medium">
          Purchase order file
        </label>
        <input
          id={inputId}
          name="file"
          type="file"
          accept={ACCEPT}
          required
          disabled={pending}
          // `ux-ui` L-6: back on the input after a refusal, the reason is read with it.
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? `${hintId} ${errorId}` : hintId}
          className="text-sm file:mr-3 file:rounded-md file:border file:bg-background file:px-2 file:py-1"
        />
        <p id={hintId} className="text-sm text-muted-foreground">
          PDF, PNG or JPEG image, Excel .xlsx, CSV or .eml email, up to 20 MB.
        </p>
      </div>
      {error ? (
        <p
          key={error.attempt}
          id={errorId}
          ref={errorRef}
          role="alert"
          tabIndex={-1}
          className="rounded-md border border-destructive/40 p-3 text-sm text-destructive outline-none focus-visible:ring-3 focus-visible:ring-ring"
        >
          {error.message}
        </p>
      ) : null}
      <div>
        {/* aria-disabled, not disabled: focus stays on the button while it uploads
            (`ux-ui` L-8); onSubmit ignores a second submit while pending. */}
        <Button type="submit" aria-disabled={pending}>
          {pending ? "Uploading…" : "Upload"}
        </Button>
      </div>
    </form>
    {/* Outside the aria-busy form, which can mute a live region inside it (`ux-ui` L-7). */}
    <PendingStatus pending={pending} label="Uploading the file" />
    </>
  );
}
