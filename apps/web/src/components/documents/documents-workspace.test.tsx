/**
 * /app/documents states (M1 PR 15, plan "States and accessibility"): pick an org, not
 * found, session ended, errors, empty, the list; filenames as text only.
 */
import { render, screen, within } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { DocumentsWorkspace } from "@/components/documents/documents-workspace";
import { api, ApiError, type Me } from "@/lib/api/client";

const requireUser = vi.hoisted(() => vi.fn());
const redirect = vi.hoisted(() =>
  vi.fn((path: string) => {
    throw new Error(`redirect:${path}`);
  }),
);
vi.mock("server-only", () => ({}));
vi.mock("@/lib/auth/session", () => ({ requireUser }));
vi.mock("next/navigation", () => ({ redirect, useRouter: () => ({ push: vi.fn() }) }));

const A = { id: "22222222-2222-4222-8222-222222222222", name: "Acme", slug: "acme", role: "owner" as const };
const B = { id: "aaaaaaaa-2222-4222-8222-222222222222", name: "Beta", slug: "beta", role: "reviewer" as const };
const DOC = {
  id: "33333333-3333-4333-8333-333333333333",
  status: "extracting" as const,
  error_code: "spend_limit_reached",
  error_message: null,
  mime: "application/pdf",
  size_bytes: 10,
  original_filename: '<img src=x onerror="alert(1)">.pdf',
  page_count: 1,
  source: "upload" as const,
  received_at: "2026-12-16T10:00:00Z",
  created_at: "2026-12-16T10:00:00Z",
  updated_at: "2026-12-16T10:00:00Z",
};

function me(...organizations: Me["organizations"]): Me {
  return { user_id: "11111111-1111-4111-8111-111111111111", organizations };
}

beforeEach(() => {
  vi.restoreAllMocks();
  requireUser.mockResolvedValue({ userId: "u", email: null, accessToken: "tok", recentEmailLinkSignIn: false });
});

describe("DocumentsWorkspace", () => {
  it("lists documents with the status in words and the filename as text", async () => {
    vi.spyOn(api, "getMe").mockResolvedValue(me(A));
    const list = vi.spyOn(api, "listDocuments").mockResolvedValue({ documents: [DOC] });

    const { container } = render(await DocumentsWorkspace({ org: undefined }));

    expect(list).toHaveBeenCalledWith("tok", A.id);
    const item = screen.getByRole("listitem");
    const link = within(item).getByRole("link");
    expect(link).toHaveTextContent(DOC.original_filename);
    expect(link).toHaveAttribute("href", `/app/documents/${DOC.id}?org=${A.id}`);
    expect(link.querySelector("bdi")).not.toBeNull();
    expect(container.querySelector("img")).toBeNull();
    expect(within(item).getByText("Paused")).toBeInTheDocument();
    expect(item.querySelector("time")).toHaveAttribute("datetime", DOC.received_at);
    expect(screen.getByLabelText("Purchase order file")).toBeInTheDocument();
  });

  it("shows the empty state and the upload form", async () => {
    vi.spyOn(api, "getMe").mockResolvedValue(me(A));
    vi.spyOn(api, "listDocuments").mockResolvedValue({ documents: [] });

    render(await DocumentsWorkspace({ org: A.id }));

    expect(screen.getByText("No documents yet")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload" })).toBeInTheDocument();
  });

  it("asks to choose when the user has several organizations", async () => {
    vi.spyOn(api, "getMe").mockResolvedValue(me(A, B));
    const list = vi.spyOn(api, "listDocuments");

    render(await DocumentsWorkspace({ org: undefined }));

    expect(screen.getByRole("heading", { name: "Choose an organization" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Beta" })).toHaveAttribute("href", `/app/documents?org=${B.id}`);
    expect(list).not.toHaveBeenCalled();
  });

  it.each([["bbbbbbbb-2222-4222-8222-222222222222"], ["acme"]])("shows not found for org %s", async (org) => {
    vi.spyOn(api, "getMe").mockResolvedValue(me(A, B));
    const list = vi.spyOn(api, "listDocuments");

    render(await DocumentsWorkspace({ org }));

    expect(screen.getByRole("alert")).toHaveTextContent("Not found");
    expect(list).not.toHaveBeenCalled();
  });

  it("keeps the upload form when the list fails, with a retry link", async () => {
    vi.spyOn(api, "getMe").mockResolvedValue(me(A));
    vi.spyOn(api, "listDocuments").mockRejectedValue(new ApiError("network"));

    render(await DocumentsWorkspace({ org: A.id }));

    expect(screen.getByRole("alert")).toHaveTextContent("Can't reach PO Agent");
    expect(screen.getByText("Try again").closest("a")).toHaveAttribute("href", `/app/documents?org=${A.id}`);
    expect(screen.getByRole("button", { name: "Upload" })).toBeInTheDocument();
  });

  it("shows the session-ended state when the API refuses the token", async () => {
    vi.spyOn(api, "getMe").mockRejectedValue(new ApiError("http", { status: 401 }));

    render(await DocumentsWorkspace({ org: A.id }));

    expect(screen.getByRole("alert")).toHaveTextContent("Your session has ended");
  });

  it("sends a user without organizations to onboarding", async () => {
    vi.spyOn(api, "getMe").mockResolvedValue(me());

    await expect(DocumentsWorkspace({ org: undefined })).rejects.toThrow("redirect:/onboarding");
  });
});
