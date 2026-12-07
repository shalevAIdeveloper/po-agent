# 0010 — Extraction schema v1 and versioning

## Context
SPEC F2 and §9 require every extraction to validate against a Pydantic schema. Every value must be nullable, so nothing is invented (principle 2), and every line keeps its `raw_text`. The M1 plan (`docs/plans/m1.md` §1) proposed the schema. The owner answered the open questions on 2026-11-14:
- **Q4:** extra header and line fields.
- **Q5:** dates are read as US MM/DD and the raw string is always kept.
- **Q6:** confidence per header and per line, plus the source page per line.
- **Q15:** prompt v1 could be rewritten in place until the first baseline.
- **Q17:** several POs in one file, and `not_a_po`.

The schema was built in M1 PR 1 (#25, `799e4ed`). It was changed once in place for `price_per` (M1-PRICE-NOTATION, owner 2026-11-24) and then frozen by the PR 9 baseline (`50adbf6`). This ADR records it as built (`apps/api/app/extraction/schema.py`), not as the plan first proposed it. It was written after the fact (Follow-up M1-ADR, owner decisions OD1–OD19 of 2026-12-07 in `docs/plans/m1.md`).

## Decision

### Shape (`po_extraction.v1`)
- **Strict models.** Every model has `extra="forbid"`: a key the schema doesn't name fails validation, so a smuggled field is rejected rather than dropped silently. **Every key is required**, so "not in the document" is an explicit `null`, never a missing key.
- **Text** is non-blank or null: `""` and whitespace-only are rejected, so absence has exactly one spelling (null). Text is kept exactly as written (not stripped).
- **Document:**
  - `schema_version: Literal["po_extraction.v1"]`
  - `document_type: "purchase_order" | "not_a_po"`
  - `header`, `header_confidence`
  - `lines` (list)
  - A validator rejects `not_a_po` with any line (Q17).
- **Header** (every field nullable):
  - `customer_name`, `customer_po_number`
  - `po_date_raw`, `po_date`, `requested_ship_date_raw`, `requested_ship_date`
  - `ship_to`, `bill_to` (Address)
  - `order_total`, `currency`, `payment_terms`, `notes`

  Q4 added `order_total`, `currency` (ISO 4217-shaped: `^[A-Z]{3}$`, as printed; the schema doesn't check the code exists) and `payment_terms`. There is no buyer contact (PII, not needed before M6) and no per-line date.
- **Address:**
  - `raw_text` (required, non-blank, as printed)
  - `name`, `attention`, `line1`, `line2`, `city`, `state`, `postal_code`, `country`: all nullable
- **Line:**
  - `raw_text` (required, non-blank: SPEC §9)
  - `line_no` (strict int or null; the schema accepts 0 and negatives, and the prompt asks for the printed line number only)
  - `line_type`: `product` | `charge` | `comment`
  - `customer_part_number`, `vendor_part_number` (Q4: POs often print both)
  - `description`
  - `qty`, `uom` (as written, no conversion: M2/M4)
  - `unit_price`, `price_per`, `extended_price`
  - `page` (strict int ≥ 1 or null, Q6)
  - `confidence`
- **Dates (Q5):** ISO `YYYY-MM-DD` or null, always next to the `*_raw` string as written. A validator rejects a parsed date whose `*_raw` is null, so every date stays traceable. The prompt reads the numbers as US MM/DD. The schema itself interprets nothing.
- **Money and quantities** (`order_total`, `qty`, `unit_price`, `extended_price`) are `Decimal`. They are exchanged as pattern-conforming strings in both directions (`^-?[0-9]+(\.[0-9]+)?$`, ASCII digits only), so no value passes through a binary float. "Pattern-conforming", not canonical: `"00012"` and `"-0"` are accepted as written.
  - Printed forms (`"1,234.50"`, `"$12"`, `"12 CS"`, `"N/C"`) and JSON numbers are rejected, never reinterpreted. The model normalizes, and `raw_text` keeps the printed form.
  - Error messages never echo the input: they go back to the model in the schema retry (ADR 0011). One exception to "nothing model-chosen": for an `extra_forbidden` error the path carries the key name the model invented, which may come from document text. `app/llm/client.py` bounds each path segment to 64 characters and escapes non-printable characters. The retry withholds such a path (ADR 0011). ADR 0014 stores the sanitized errors as they are.
- **`price_per`** (M1-PRICE-NOTATION) is the quantity the printed `unit_price` is for:
  - `"100"` for `/C`, `"1000"` for `/M`, N for an explicit "per N".
  - Null for `/EA` and when the document gives none.
  - A positive whole-number string of at most 6 digits (`^[1-9][0-9]{0,5}$`), backed by `Decimal`.
  - `unit_price` is never divided by it, it is never computed, and a pack size (`BX/100`) is not a `price_per`. It is not grounded either (ADR 0011).
- **Nothing is computed:** `extended_price` and `order_total` are only ever the printed values (F4 compares later, ADR 0016). `confidence` and `header_confidence` are a number in 0–1 (strict: booleans and strings rejected, no NaN/inf): the model's uncalibrated self-report (Q6). Calibration is out of M1.

### What is not in the schema
- **Warnings** (grounding, consistency, input warnings with `details`) and **sources** (the spreadsheet cell of each header fact) live on `ExtractionResult` next to the extraction, not in it (ADR 0011, 0012, 0016). Storing them is ADR 0014's.
- **Q17's `multiple_pos_suspected` warning was never built.** No code and no prompt rule detects a second PO in one file (checked 2026-12-07: no such code in `app/` or `app/prompts/`). Building it now means a prompt change, and with it a live eval run. **Deferred to M6** (owner OD4, 2026-12-07), where email attachments are split into child documents. New Follow-up M6-MULTI-PO. Until then a file with two POs gives one extraction of whatever the model reads, with no flag.
- **Email `page`** is set to null in code after the call (`pipeline.without_pages`, ADR 0016). That is post-processing; the schema still allows a page on any line.

### Versioning
- `SCHEMA_VERSION = "po_extraction.v1"`. Every extraction and every eval `expected.json` carries it. ADR 0014 stores it per extraction.
- The JSON Schema is committed as `app/extraction/po_extraction.v1.schema.json` (regenerate with `uv run python -m app.extraction.schema <file>`). A drift test fails when the model and the file differ. **A second test pins the SHA-256 of `po_extraction.v1.schema.json`** (lands in PR 10, `qa`). The drift test alone would let an in-place edit pass if model and file were changed together; the pinned hash makes any change to frozen v1 fail.
- The structured-output request sends a transformed copy, because the API supports only a subset of JSON Schema. Pydantic re-validates the full constraints (ADR 0011).
- **A breaking change is a new module and a new `schema_version` (`po_extraction.v2`)**, never an edit of v1.
- **The one exception (owner, 2026-11-24):** `price_per` was added to v1 in place. That was before any extraction was stored and before the first eval baseline. **From the PR 9 baseline (`50adbf6`) on, v1 is frozen.** Prompt versions follow the same rule (ADR 0011, ADR 0017).
- `column_mapping.v1` (the spreadsheet mapping answer) is a separate, internal schema with its own committed JSON Schema (ADR 0012). It is never stored as an extraction.

## Consequences
- A stored extraction is always readable against one fixed schema version. M2/M3 code switches on `schema_version`, never on shape.
- Adding a field (for example per-line requested date, buyer contact, `multiple_pos_suspected` as a field) means v2. That brings a new prompt version, a live eval run and a new baseline (SPEC §11).
- Strings for numbers make the database store them as text inside `parsed` jsonb. Consumers parse them with `Decimal`, never `float`.
- A file with several POs is under-reported until M6 (M6-MULTI-PO). The reviewer sees the source document next to the extraction in M3.
