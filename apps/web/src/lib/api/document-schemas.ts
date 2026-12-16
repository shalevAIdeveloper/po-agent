import { z } from "zod";

import type { components } from "@/lib/api/schema";

type Schemas = components["schemas"];

// M1 PR 15 (plan D2, Q-PR15-10): runtime checks for the documents API, tied to the
// generated OpenAPI types with `satisfies` (ADR 0006). Every string here is document
// content or derived from it: it is rendered as text only, never as HTML.

const DOCUMENT_STATUSES = ["awaiting_upload", "received", "extracting", "extracted", "failed"] as const;
export type DocumentStatus = (typeof DOCUMENT_STATUSES)[number];

const documentFields = {
  id: z.uuid(),
  status: z.enum(DOCUMENT_STATUSES),
  error_code: z.string().nullable(),
  error_message: z.string().nullable().optional(),
  mime: z.string(),
  size_bytes: z.number().int(),
  original_filename: z.string(),
  page_count: z.number().int().nullable(),
  source: z.enum(["upload", "email"]),
  received_at: z.iso.datetime({ offset: true }),
  created_at: z.iso.datetime({ offset: true }),
  updated_at: z.iso.datetime({ offset: true }),
};

export const documentSchema = z.object(documentFields) satisfies z.ZodType<Schemas["Document"]>;

export const documentListSchema = z.object({
  documents: z.array(documentSchema),
}) satisfies z.ZodType<Schemas["DocumentList"]>;

export const uploadResponseSchema = z.object({
  ...documentFields,
  duplicate: z.boolean(),
}) satisfies z.ZodType<Schemas["DocumentUploadResponse"]>;

// Decimals arrive as strings and stay strings (no float drift, no re-formatting).
const decimal = z.string().regex(/^-?[0-9]+(\.[0-9]+)?$/);
const text = z.string().min(1);
const isoDate = z.iso.date();

const addressSchema = z.strictObject({
  raw_text: text,
  name: text.nullable(),
  attention: text.nullable(),
  line1: text.nullable(),
  line2: text.nullable(),
  city: text.nullable(),
  state: text.nullable(),
  postal_code: text.nullable(),
  country: text.nullable(),
}) satisfies z.ZodType<Schemas["Address"]>;

const headerSchema = z.strictObject({
  customer_name: text.nullable(),
  customer_po_number: text.nullable(),
  po_date_raw: text.nullable(),
  po_date: isoDate.nullable(),
  requested_ship_date_raw: text.nullable(),
  requested_ship_date: isoDate.nullable(),
  ship_to: addressSchema.nullable(),
  bill_to: addressSchema.nullable(),
  order_total: decimal.nullable(),
  currency: z.string().regex(/^[A-Z]{3}$/).nullable(),
  payment_terms: text.nullable(),
  notes: text.nullable(),
}) satisfies z.ZodType<Schemas["PurchaseOrderHeader"]>;

const lineSchema = z.strictObject({
  raw_text: text,
  line_no: z.number().int().nullable(),
  line_type: z.enum(["product", "charge", "comment"]),
  customer_part_number: text.nullable(),
  vendor_part_number: text.nullable(),
  description: text.nullable(),
  qty: decimal.nullable(),
  uom: text.nullable(),
  unit_price: decimal.nullable(),
  price_per: z.string().regex(/^[1-9][0-9]{0,5}$/).nullable(),
  extended_price: decimal.nullable(),
  page: z.number().int().min(1).nullable(),
  confidence: z.number().min(0).max(1),
}) satisfies z.ZodType<Schemas["PurchaseOrderLine"]>;

export const purchaseOrderSchema = z.strictObject({
  schema_version: z.literal("po_extraction.v1"),
  document_type: z.enum(["purchase_order", "not_a_po"]),
  header: headerSchema,
  header_confidence: z.number().min(0).max(1),
  lines: z.array(lineSchema),
}) satisfies z.ZodType<Schemas["PurchaseOrderExtraction"]>;

type ExtractionView = Pick<
  Schemas["DocumentExtraction"],
  "id" | "status" | "error_code" | "error_message" | "parsed" | "grounding_checked"
> & { warnings: Pick<Schemas["ExtractionWarningView"], "code" | "path">[] };

// Only what the JSON view shows (Q-PR15-7): `sources`, warning `details`, model and
// versions are dropped here, so they never reach a component.
export const extractionSchema = z.object({
  id: z.uuid(),
  status: z.enum(["running", "succeeded", "failed"]),
  error_code: z.string().nullable(),
  error_message: z.string().nullable(),
  parsed: purchaseOrderSchema.nullable(),
  warnings: z.array(z.object({ code: z.string(), path: z.string().nullable() })),
  grounding_checked: z.boolean().nullable(),
}) satisfies z.ZodType<ExtractionView>;

export type DocumentView = z.infer<typeof documentSchema>;
export type DocumentList = z.infer<typeof documentListSchema>;
export type UploadResult = Pick<z.infer<typeof uploadResponseSchema>, "id" | "duplicate">;
export type PurchaseOrder = z.infer<typeof purchaseOrderSchema>;
export type ExtractionResult = z.infer<typeof extractionSchema>;
