/**
 * /app/documents/<id> states (M1 PR 15): read + JSON, failed with the API's sentence,
 * paused, being read (polling), not found, errors, the duplicate notice.
 */
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { DocumentDetail } from "@/components/documents/document-detail";
import { api, ApiError, type Me } from "@/lib/api/client";
import type { DocumentView, ExtractionResult } from "@/lib/api/document-schemas";
import { DUPLICATE_NOTICE } from "@/lib/documents/messages";

const requireUser = vi.hoisted(() => vi.fn());
vi.mock("server-only", () => ({}));
vi.mock("@/lib/auth/session", () => ({ requireUser }));
vi.mock("next/navigation", () => ({
  redirect: vi.fn(),
  useRouter: () => ({ refresh: vi.fn(), push: vi.fn() }),
}));

const ORG = { id: "22222222-2222-4222-8222-222222222222", name: "Acme", slug: "acme", role: "reviewer" as const };
const ID = "33333333-3333-4333-8333-333333333333";
const ME: Me = { user_id: "11111111-1111-4111-8111-111111111111", organizations: [ORG] };

function doc(overrides: Partial<DocumentView> = {}): DocumentView {
  return {
    id: ID,
    status: "extracted",
    error_code: null,
    error_message: null,
    mime: "application/pdf",
    size_bytes: 10,
    original_filename: "po-1.pdf",
    page_count: 1,
    source: "upload",
    received_at: "2026-12-16T10:00:00Z",
    created_at: "2026-12-16T10:00:00Z",
    updated_at: "2026-12-16T10:00:00Z",
    ...overrides,
  };
}

const EXTRACTION: ExtractionResult = {
  id: "44444444-4444-4444-8444-444444444444",
  status: "succeeded",
  error_code: null,
  error_message: null,
  parsed: {
    schema_version: "po_extraction.v1",
    document_type: "not_a_po",
    header: {
      customer_name: null,
      customer_po_number: null,
      po_date_raw: null,
      po_date: null,
      requested_ship_date_raw: null,
      requested_ship_date: null,
      ship_to: null,
      bill_to: null,
      order_total: null,
      currency: null,
      payment_terms: null,
      notes: null,
    },
    header_confidence: 0.1,
    lines: [],
  },
  warnings: [],
  grounding_checked: true,
};

beforeEach(() => {
  vi.restoreAllMocks();
  requireUser.mockResolvedValue({ userId: "u", email: null, accessToken: "tok", recentEmailLinkSignIn: false });
  vi.spyOn(api, "getMe").mockResolvedValue(ME);
});

describe("DocumentDetail", () => {
  it("shows a read document with its JSON", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue(doc());
    const getExtraction = vi.spyOn(api, "getExtraction").mockResolvedValue(EXTRACTION);

    const { container } = render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(getExtraction).toHaveBeenCalledWith("tok", ORG.id, ID);
    expect(screen.getByText("Read")).toBeInTheDocument();
    expect(container.querySelector("pre")?.textContent).toBe(JSON.stringify(EXTRACTION.parsed, null, 2));
    expect(screen.queryByText(/Not finished yet/)).toBeNull();
  });

  it("shows a failed document with the API's sentence and no extraction call", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue(
      doc({ status: "failed", error_code: "too_many_pages", error_message: "This PDF has more than 20 pages." }),
    );
    const getExtraction = vi.spyOn(api, "getExtraction");

    const { container } = render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(screen.getByText("Couldn't be read")).toBeInTheDocument();
    expect(screen.getByText("This PDF has more than 20 pages.")).toBeInTheDocument();
    expect(getExtraction).not.toHaveBeenCalled();
    expect(container.querySelector("pre")).toBeNull();
  });

  it("says how to finish a document whose upload didn't finish, and doesn't poll", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue(doc({ status: "awaiting_upload" }));

    render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(screen.getByText("Upload not finished")).toBeInTheDocument();
    expect(screen.getByText("The file didn't finish uploading. Upload it again to continue.")).toBeInTheDocument();
  });

  it("shows a spend-capped document as paused with its sentence", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue(
      doc({ status: "extracting", error_code: "spend_limit_reached", error_message: "Paused until midnight UTC." }),
    );

    render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(screen.getByText("Paused")).toBeInTheDocument();
    expect(screen.getByText("Paused until midnight UTC.")).toBeInTheDocument();
  });

  it.each([
    ["received", "Waiting to be read"],
    ["extracting", "Being read"],
  ] as const)("shows %s while it is being processed", async (status, label) => {
    vi.spyOn(api, "getDocument").mockResolvedValue(doc({ status }));
    const getExtraction = vi.spyOn(api, "getExtraction");

    render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(screen.getByText(label)).toBeInTheDocument();
    expect(getExtraction).not.toHaveBeenCalled();
  });

  it("shows the duplicate notice", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue(doc({ status: "received" }));

    render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: true }));

    expect(screen.getByText(DUPLICATE_NOTICE)).toBeInTheDocument();
  });

  it.each([
    ["the API's 404", () => Promise.reject(new ApiError("http", { status: 404, code: "document_not_found" }))],
  ])("shows not found for %s", async (_name, answer) => {
    vi.spyOn(api, "getDocument").mockImplementation(answer);

    render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(screen.getByRole("alert")).toHaveTextContent("Not found");
  });

  it("shows not found for an id that is not a UUID, without calling the API", async () => {
    const getDocument = vi.spyOn(api, "getDocument");

    render(await DocumentDetail({ id: "../orgs", org: ORG.id, duplicate: false }));

    expect(screen.getByRole("alert")).toHaveTextContent("Not found");
    expect(getDocument).not.toHaveBeenCalled();
  });

  it("offers a retry when the document can't be loaded", async () => {
    vi.spyOn(api, "getDocument").mockRejectedValue(new ApiError("network"));

    render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(screen.getByRole("alert")).toHaveTextContent("Can't reach PO Agent");
    expect(screen.getByText("Try again").closest("a")).toHaveAttribute("href", `/app/documents/${ID}?org=${ORG.id}`);
  });

  it("keeps the status when the extraction can't be loaded", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue(doc());
    vi.spyOn(api, "getExtraction").mockRejectedValue(new ApiError("invalid_response", { status: 200 }));

    render(await DocumentDetail({ id: ID, org: ORG.id, duplicate: false }));

    expect(screen.getByText("Read")).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("Unexpected response");
  });

  it("shows not found for an org the user isn't in", async () => {
    const getDocument = vi.spyOn(api, "getDocument");

    render(await DocumentDetail({ id: ID, org: "bbbbbbbb-2222-4222-8222-222222222222", duplicate: false }));

    expect(screen.getByRole("alert")).toHaveTextContent("Not found");
    expect(getDocument).not.toHaveBeenCalled();
  });
});
