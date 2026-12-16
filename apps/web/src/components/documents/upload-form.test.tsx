import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { MAX_UPLOAD_BYTES, UploadForm } from "@/components/documents/upload-form";
import { uploadMessage } from "@/lib/documents/messages";

const push = vi.hoisted(() => vi.fn());
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));

const ORG = "22222222-2222-4222-8222-222222222222";
const DOC = "33333333-3333-4333-8333-333333333333";

function reply(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), { status });
}

function chooseFile(file: File) {
  const input = screen.getByLabelText("Purchase order file");
  fireEvent.change(input, { target: { files: [file] } });
}

function submit() {
  fireEvent.submit(screen.getByRole("button", { name: /upload/i }).closest("form")!);
}

const pdf = () => new File(["%PDF-1.7"], "po.pdf", { type: "application/pdf" });

let fetchMock: ReturnType<typeof vi.fn<typeof fetch>>;

beforeEach(() => {
  fetchMock = vi.fn<typeof fetch>();
  vi.stubGlobal("fetch", fetchMock);
  push.mockReset();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("UploadForm", () => {
  it("labels the input and describes the accepted files", () => {
    render(<UploadForm orgId={ORG} />);
    const input = screen.getByLabelText("Purchase order file");
    expect(input).toHaveAttribute("type", "file");
    expect(input).toHaveAccessibleDescription(/up to 20 MB/);
  });

  it("posts the file to /upload for the org and opens the new document", async () => {
    fetchMock.mockResolvedValue(reply({ id: DOC, duplicate: false }, 201));
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();

    await waitFor(() => expect(push).toHaveBeenCalledWith(`/app/documents/${DOC}?org=${ORG}`));
    const [url, init] = fetchMock.mock.calls[0] ?? [];
    expect(url).toBe(`/upload?org=${ORG}`);
    expect(init?.method).toBe("POST");
    const sent = (init?.body as FormData).get("file");
    expect(sent).toBeInstanceOf(File);
    expect((sent as File).name).toBe("po.pdf");
  });

  it("opens an already uploaded document with the duplicate notice", async () => {
    fetchMock.mockResolvedValue(reply({ id: DOC, duplicate: true }));
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();

    await waitFor(() => expect(push).toHaveBeenCalledWith(`/app/documents/${DOC}?org=${ORG}&duplicate=1`));
  });

  it("shows the uploading state while sending", async () => {
    let finish: (response: Response) => void = () => undefined;
    fetchMock.mockReturnValue(new Promise((resolve) => (finish = resolve)));
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();

    const button = await screen.findByRole("button", { name: "Uploading…" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).not.toBeDisabled();
    expect(button.closest("form")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByText("Uploading the file")).toBeInTheDocument();
    await act(async () => finish(reply({ id: DOC, duplicate: false }, 201)));
  });

  it.each([
    [415, "unsupported_type"],
    [413, "file_too_large"],
    [429, "daily_limit_reached"],
    [409, "upload_in_progress"],
    [403, "forbidden"],
    [500, "something_new"],
  ])("shows the sentence for %i %s and moves focus to it", async (status, code) => {
    fetchMock.mockResolvedValue(reply({ error: code }, status));
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();

    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(uploadMessage(code));
    // Focus moves in an effect after the alert renders.
    await waitFor(() => expect(alert).toHaveFocus());
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(push).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Upload" })).not.toHaveAttribute("aria-disabled", "true");
    const input = screen.getByLabelText("Purchase order file");
    expect(input).toHaveAttribute("aria-invalid", "true");
    expect(input).toHaveAccessibleDescription(expect.stringContaining(uploadMessage(code)));
  });

  it("sends a refused upload once when its code isn't retryable", async () => {
    // `qa` T10 U1: only upload_incomplete and busy are retried.
    fetchMock.mockResolvedValue(reply({ error: "file_too_large" }, 413));
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();

    await screen.findByRole("alert");
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("refuses a file over 20 MiB before sending anything", async () => {
    render(<UploadForm orgId={ORG} />);
    const big = new File(["x"], "big.pdf");
    Object.defineProperty(big, "size", { value: MAX_UPLOAD_BYTES + 1 });
    chooseFile(big);

    submit();

    expect(await screen.findByRole("alert")).toHaveTextContent(uploadMessage("file_too_large"));
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("sends a file of exactly 20 MiB", async () => {
    fetchMock.mockResolvedValue(reply({ id: DOC, duplicate: false }, 201));
    render(<UploadForm orgId={ORG} />);
    const edge = new File(["x"], "edge.pdf");
    Object.defineProperty(edge, "size", { value: MAX_UPLOAD_BYTES });
    chooseFile(edge);

    submit();

    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
  });

  it("asks for a file when none is chosen", async () => {
    render(<UploadForm orgId={ORG} />);
    submit();
    expect(await screen.findByRole("alert")).toHaveTextContent("Choose a file to upload.");
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it.each(["upload_incomplete", "busy"])("retries %s once after Retry-After, capped at 5 s", async (code) => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock
      .mockResolvedValueOnce(reply({ error: code, retryAfterSeconds: 300 }, code === "busy" ? 503 : 409))
      .mockResolvedValueOnce(reply({ id: DOC, duplicate: true }));
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await act(async () => vi.advanceTimersByTime(4_900));
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await act(async () => vi.advanceTimersByTime(200));

    await waitFor(() => expect(push).toHaveBeenCalled());
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("retries only once, then shows the sentence", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    fetchMock.mockImplementation(async () => reply({ error: "busy", retryAfterSeconds: 1 }, 503));
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();
    await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
    await act(async () => vi.advanceTimersByTime(10_000));

    expect(await screen.findByRole("alert")).toHaveTextContent(uploadMessage("busy"));
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it.each([
    ["a network failure", () => Promise.reject(new TypeError("Failed to fetch")), "network"],
    ["a non-JSON answer", () => Promise.resolve(new Response("<html>", { status: 502 })), "invalid_response"],
  ])("shows a sentence for %s", async (_name, answer, code) => {
    fetchMock.mockImplementation(answer);
    render(<UploadForm orgId={ORG} />);
    chooseFile(pdf());

    submit();

    expect(await screen.findByRole("alert")).toHaveTextContent(uploadMessage(code));
  });
});
