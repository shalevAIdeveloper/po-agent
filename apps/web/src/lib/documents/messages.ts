import type { DocumentStatus } from "@/lib/api/document-schemas";

import inputMessages from "./upload-input-messages.json";

// M1 PR 15 (plan D3, Q-PR15-8). Facts only, no advice. The API answers an upload
// refusal with a code; the sentence lives here. The input sentences (413/415) are the
// owner's, copied verbatim from `apps/api/app/extraction/inputs/messages.py` and
// checked equal by `apps/api/tests/test_web_messages.py`. A document's own failure
// sentence comes from the API (`error_message`), never from this file.

export type StatusView = DocumentStatus | "paused";

export const STATUS_LABELS: Readonly<Record<StatusView, string>> = {
  awaiting_upload: "Upload not finished",
  received: "Waiting to be read",
  extracting: "Being read",
  paused: "Paused",
  extracted: "Read",
  failed: "Couldn't be read",
};

/** The spend cap defers a document until UTC midnight (ADR 0014): shown as paused. */
export const PAUSED_CODE = "spend_limit_reached";

export function statusView(status: DocumentStatus, errorCode: string | null): StatusView {
  return status === "extracting" && errorCode === PAUSED_CODE ? "paused" : status;
}

const INPUT_MESSAGES: Readonly<Record<string, string>> = inputMessages;

const UPLOAD_MESSAGES: Readonly<Record<string, string>> = {
  ...INPUT_MESSAGES,
  // Our own route.
  forbidden: "This upload didn't come from this page. Reload the page and try again.",
  unauthenticated: "Your session has ended. Sign in again, then upload the file.",
  invalid_org: "Choose an organization before uploading.",
  // The API (ADR 0014 "PR 13 as built").
  organization_not_found: "This organization doesn't exist, or you're not a member of it.",
  invalid_request: "The upload didn't arrive complete. Try again.",
  invalid_filename: "The file name can't be used. Rename the file and upload it again.",
  empty_file: "This file is empty.",
  upload_mismatch: "The file changed while it was being uploaded. Upload it again.",
  upload_timeout: "The upload took too long. Check your connection and try again.",
  unsupported_media_type: "The upload wasn't sent as a file. Choose the file and try again.",
  upload_in_progress: "This file is being uploaded by someone else in your organization right now.",
  upload_incomplete: "The upload hasn't finished yet. Try again in a moment.",
  daily_limit_reached:
    "Your organization reached today's upload limit. Uploads resume after midnight UTC.",
  busy: "The service is busy. Try again in a moment.",
  storage_unavailable: "File storage isn't available right now. Try again in a moment.",
  internal_error: "Something went wrong on our side. Try again in a moment.",
  // Transport.
  network: "PO Agent didn't respond. Check your connection and try again.",
  invalid_response: "The service returned something we couldn't read. Try again in a moment.",
};

export const GENERIC_UPLOAD_MESSAGE = "The file couldn't be uploaded. Try again in a moment.";

/** The sentence for an upload refusal code; unknown codes get the generic sentence. */
export function uploadMessage(code: string): string {
  // Own keys only: "__proto__" or "toString" must not reach Object.prototype.
  const message = Object.hasOwn(UPLOAD_MESSAGES, code) ? UPLOAD_MESSAGES[code] : undefined;
  return message ?? GENERIC_UPLOAD_MESSAGE;
}

/** Every code with its own sentence (tests). */
export const KNOWN_UPLOAD_CODES: readonly string[] = Object.keys(UPLOAD_MESSAGES);

export const DUPLICATE_NOTICE = "This file was already uploaded. Showing the existing document.";
