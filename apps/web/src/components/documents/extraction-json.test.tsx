import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";

import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { ExtractionJson } from "@/components/documents/extraction-json";
import type { ExtractionResult, PurchaseOrder } from "@/lib/api/document-schemas";

// Untrusted document text (principle 3): every value shows verbatim as text.
const HOSTILE = [
  "<script>alert(1)</script>",
  '<img src=x onerror="alert(1)">',
  "javascript:alert(1)",
  "https://evil.example/pay",
  "**bold** [link](https://evil.example)",
];

const PARSED: PurchaseOrder = {
  schema_version: "po_extraction.v1",
  document_type: "purchase_order",
  header: {
    customer_name: HOSTILE[0] ?? null,
    customer_po_number: "PO-1",
    po_date_raw: null,
    po_date: null,
    requested_ship_date_raw: null,
    requested_ship_date: null,
    ship_to: null,
    bill_to: null,
    order_total: "1234.50",
    currency: "USD",
    payment_terms: HOSTILE[2] ?? null,
    notes: HOSTILE[3] ?? null,
  },
  header_confidence: 0.9,
  lines: [
    {
      raw_text: HOSTILE[1] ?? "x",
      line_no: 1,
      line_type: "product",
      customer_part_number: "A-1",
      vendor_part_number: null,
      description: HOSTILE[4] ?? null,
      qty: "2.500",
      uom: "EA",
      unit_price: "0.10",
      price_per: null,
      extended_price: null,
      page: 1,
      confidence: 0.8,
    },
  ],
};

function extraction(overrides: Partial<ExtractionResult> = {}): ExtractionResult {
  return {
    id: "44444444-4444-4444-8444-444444444444",
    status: "succeeded",
    error_code: null,
    error_message: null,
    parsed: PARSED,
    warnings: [],
    grounding_checked: true,
    ...overrides,
  };
}

describe("ExtractionJson", () => {
  it("shows the parsed JSON verbatim, as text only", () => {
    const { container } = render(<ExtractionJson extraction={extraction()} />);

    const pre = container.querySelector("pre");
    expect(pre?.textContent).toBe(JSON.stringify(PARSED, null, 2));
    for (const value of HOSTILE) {
      expect(pre?.textContent).toContain(JSON.stringify(value).slice(1, -1));
    }
    expect(container.querySelector("script, img, a, strong, b")).toBeNull();
  });

  it("keeps decimals as the API's strings and nulls as null", () => {
    const { container } = render(<ExtractionJson extraction={extraction()} />);
    const text = container.querySelector("pre")?.textContent ?? "";
    expect(text).toContain('"qty": "2.500"');
    expect(text).toContain('"order_total": "1234.50"');
    expect(text).toContain('"po_date": null');
  });

  it("is a labelled, focusable region", () => {
    render(<ExtractionJson extraction={extraction()} />);
    const pre = screen.getByRole("region", { name: "Extracted data as JSON" });
    expect(pre.tagName).toBe("PRE");
    expect(pre).toHaveAttribute("tabindex", "0");
  });

  it("lists warnings by code and path", () => {
    render(
      <ExtractionJson
        extraction={extraction({ warnings: [{ code: "ungrounded", path: "lines.0.qty" }, { code: "notes_cut", path: null }] })}
      />,
    );
    const list = screen.getByRole("list", { name: "Warnings" });
    expect(list).toHaveTextContent("ungrounded at lines.0.qty");
    expect(list).toHaveTextContent("notes_cut");
  });

  it.each([
    [true, "Checked against the document text"],
    [false, "Not checked"],
    [null, "Not checked"],
  ])("shows grounding_checked %s as %j", (value, text) => {
    render(<ExtractionJson extraction={extraction({ grounding_checked: value })} />);
    expect(screen.getByText(text)).toBeInTheDocument();
  });

  it.each([
    ["a failed extraction", { status: "failed" as const }],
    ["a running extraction", { status: "running" as const, parsed: null }],
    ["no parsed value", { parsed: null }],
  ])("says the data isn't available for %s", (_name, overrides) => {
    const { container } = render(<ExtractionJson extraction={extraction(overrides)} />);
    expect(container.querySelector("pre")).toBeNull();
    expect(screen.getByText("The extracted data isn't available.")).toBeInTheDocument();
  });
});

describe("documents UI source", () => {
  function files(dir: string): string[] {
    return readdirSync(dir).flatMap((name) => {
      const path = join(dir, name);
      return statSync(path).isDirectory() ? files(path) : [path];
    });
  }

  it("never injects HTML", () => {
    const roots = ["src/components/documents", "src/app/app/documents", "src/app/upload", "src/lib/documents"];
    const sources = roots.flatMap(files).filter((path) => /\.tsx?$/.test(path) && !path.includes(".test."));
    expect(sources.length).toBeGreaterThan(5);
    for (const path of sources) {
      expect(readFileSync(path, "utf8"), path).not.toMatch(/dangerouslySetInnerHTML|innerHTML|linkify/);
    }
  });
});
