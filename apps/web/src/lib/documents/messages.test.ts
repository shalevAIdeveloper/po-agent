import { describe, expect, it } from "vitest";

import {
  GENERIC_UPLOAD_MESSAGE,
  KNOWN_UPLOAD_CODES,
  STATUS_LABELS,
  statusView,
  uploadMessage,
} from "@/lib/documents/messages";

import inputMessages from "./upload-input-messages.json";

// Every code POST /documents or the /upload route can answer (ADR 0014 "PR 13 as
// built", `apps/api/app/uploads.py`, `services/documents.py`, the route).
const API_AND_ROUTE_CODES = [
  "forbidden",
  "unauthenticated",
  "invalid_org",
  "organization_not_found",
  "invalid_request",
  "invalid_filename",
  "empty_file",
  "upload_mismatch",
  "upload_timeout",
  "unsupported_media_type",
  "upload_in_progress",
  "upload_incomplete",
  "file_too_large",
  "daily_limit_reached",
  "busy",
  "storage_unavailable",
  "internal_error",
  "network",
  "invalid_response",
];

describe("upload messages", () => {
  it.each([...API_AND_ROUTE_CODES, ...Object.keys(inputMessages)])("%s has its own sentence", (code) => {
    const message = uploadMessage(code);
    expect(message).not.toBe(GENERIC_UPLOAD_MESSAGE);
    expect(message).toMatch(/^[A-Z].*\.$/);
    expect(message).not.toMatch(/[{}<>]|undefined|null/);
  });

  it("uses the owner's input sentences verbatim", () => {
    for (const [code, sentence] of Object.entries(inputMessages)) {
      expect(uploadMessage(code)).toBe(sentence);
    }
  });

  it.each(["unknown_code", "", "__proto__", "constructor", "toString", "http_error"])(
    "gives %j the generic sentence",
    (code) => {
      expect(uploadMessage(code)).toBe(GENERIC_UPLOAD_MESSAGE);
    },
  );

  it("lists no code without a sentence", () => {
    for (const code of KNOWN_UPLOAD_CODES) {
      expect(uploadMessage(code)).not.toBe(GENERIC_UPLOAD_MESSAGE);
    }
  });

  it("says when uploads resume after the daily limit", () => {
    expect(uploadMessage("daily_limit_reached")).toContain("midnight UTC");
  });
});

describe("status labels", () => {
  it("labels every status in words, not colour", () => {
    for (const label of Object.values(STATUS_LABELS)) {
      expect(label.length).toBeGreaterThan(2);
    }
  });

  it("shows a document deferred by the spend cap as paused", () => {
    expect(statusView("extracting", "spend_limit_reached")).toBe("paused");
    expect(statusView("extracting", null)).toBe("extracting");
    expect(statusView("failed", "spend_limit_reached")).toBe("failed");
    expect(statusView("extracted", null)).toBe("extracted");
  });
});
