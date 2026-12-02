# M1 PR `feature/extraction-checks` (→ `m1/engine`, after PR 9): plan (prepared by `chief`)

> Status: **approved by the owner 2026-12-02**: Q-W1…Q-W11 as recommended (separate PR after PR 9). Source: lecturer feedback relayed by the owner. Read: `CLAUDE.md`, `docs/SPEC.md` §F4 and §milestones, `docs/progress.md`, `docs/plans/m1.md`, `docs/plans/m1-pr8.md` (style); code: `app/extraction/{extract,grounding,spreadsheet,pipeline,schema}.py`, `app/extraction/inputs/{__init__,pdf}.py`, `app/llm/types.py`, `evals/{scoring,baseline,cases,run}.py`, `evals/generate/meta.py`, `tests/evals/{test_fixtures,test_oracle}.py`, fixture metas and truths.

## Goal
Add three **flag-only** checks after the model call. None of them changes a value.
1. **Per-line grounding.** Each line's `qty`, `unit_price` and `extended_price` must be printed in that line's own `raw_text`, and the `raw_text` must be in the document.
2. **Arithmetic consistency.** `qty × unit_price ÷ price_per` must match `extended_price` on each line, and the sum of the lines must match `order_total`.
3. **Unverified marker.** An extraction that grounding couldn't check (image-only input) carries an explicit `not_verified_against_source` warning.

### Acceptance criteria (testable)
1. **Model input unchanged.** No change to `app/prompts/**`, `app/extraction/schema.py`, `po_extraction.v1.schema.json`, `column_mapping*`, `app/llm/**` or `extract.build_content` / `document_id`. `git diff` of `apps/api/evals/recordings/**` is empty, and `uv run python -m evals.run --replay --fail-on-regression` replays every cassette with no miss (no 22).
2. **Codes.** `WarningCode` gains exactly `raw_text_not_found`, `line_ungrounded`, `extended_price_mismatch`, `order_total_mismatch`, `not_verified_against_source`, `check_failed` (names per Q-W8). Every new warning has `details=None`. No value or document text appears in any warning or log line, tested with a marker value.
3. **(1)** On text inputs:
   - a line whose `raw_text` is not in the folded source gets `raw_text_not_found` at `lines.<i>.raw_text`;
   - a non-null `qty` / `unit_price` / `extended_price` that is printed somewhere in the document but not in its line's `raw_text` gets `line_ungrounded` at `lines.<i>.<field>`;
   - a value printed nowhere keeps today's `ungrounded` only (no double flag).
4. **(2)** On any extracted `purchase_order`, with `Decimal` arithmetic only and the tolerances of Q-W5:
   - a line with `qty`, `unit_price` and `extended_price` all non-null gets `extended_price_mismatch` when `|qty × unit_price − extended_price × (price_per or 1)| > tol × (price_per or 1)`;
   - `order_total_mismatch` at `header.order_total` when the lines don't sum to it.
   - A missing value gives no warning. `not_a_po` gives none.
   - Values over `MAX_DIGITS` digits are skipped, never raised on.
5. **(3)** An extracted result with `grounding_checked == False` has exactly one `not_verified_against_source` at path `document`. A failed result has none.
6. **Paid call is safe.** If any new check raises, the result is still `extracted` with all `calls` kept, plus `check_failed` at `checks.<name>`. The log line carries `error_type` only.
7. **Eval metas.** Every meta's `expected_extraction_warnings` equals what the new checks give on the **truth** (sheets: on the oracle extraction), produced by the generator, and `evals.generate --check` passes. `test_fixtures` / `test_oracle` assert this per case.
8. **Baseline.** A new `baseline.json` (written with `--replay --write-baseline`) differs from PR 9's only in `fixture_set_sha256` and the warning counters; every field, line, invented and cost count is byte-identical (checked by a qa script, result in the PR body). `evals` is green on `m1/engine` with `--fail-on-regression`.
9. **Quality gates.** `ruff check`, `ruff format --check`, `mypy app tools evals` and `pytest` are green. The `qa` mutation pass has no unexplained survivors. `sec` finds 0 critical/high.

## Model input: does anything sent to the model change? **No.** Evidence:
- `extract.py:257-268`: the request is `prompt.system` + `build_content(...)` + `PurchaseOrderExtraction` + settings. `call_with_retry` runs at `:268`, and the retry sends validation errors, never warnings. Grounding runs afterwards on the parsed result (`:281-291`). The new checks go in the same place.
- `spreadsheet.py:347` (`map_columns`) runs before `build_extraction` (`:365`) and the grounding self-check (`:376-382`). The new checks go after `:382`.
- `pipeline.py:67-73`: the dispatch is unchanged.
- `llm/types.py:90-117` `fingerprint()` covers `system`, `content`, `schema_sha256` of `output_model`'s JSON Schema, model, effort, max tokens, prompt/schema version. `WarningCode` (`grounding.py:71`) and `ExtractionResult` (`extract.py:150`) are in none of these.
- `extract.py:219-225`: the `document_id` payload is unchanged.
- **Guard:** if any task finds it needs a schema or prompt field, we stop and ask. That would mean a new fingerprint, re-recording and a live run.
- `evals/generate/meta.py:103` validates `WarningMeta.code` against `WarningCode`, so the metas accept the new codes once they are added.

## Decisions (proposed)

### D1. Where the checks live
- New `app/extraction/checks.py`:
  - `check_line_grounding(extraction, source_text)`
  - `check_consistency(extraction)`
  - `run_checks(extraction, source_text | None) -> (warnings, grounding_checked)`
- `extract_po` and `extract_spreadsheet` both call `run_checks`.
- `check_grounding` itself stays unchanged. `test_expected_values_are_grounded_in_the_text` pins its exact output against the metas, so it is kept as is and new tests cover the new checks.
- **Order is fixed:** grounding → line grounding → consistency → `not_verified` / `check_failed`. `test_oracle` compares ordered lists.
- **Reuse:** `grounding._numbers` / `_fold` / `MAX_DIGITS` become module-public, with the same behaviour.
- Each check has its own `try/except Exception`, following the `sec` M1 pattern.

### D2. Per-line grounding (1)
- **Numbers:** compared by value against `_numbers(line.raw_text)`. This is the Q16 tokenizer: `$` and thousands separators removed, sign ignored, NFKC, more than 40 digits never matches. `price_per` is not checked, as in Q16 ("/C").
- **Double flags:** `line_ungrounded` is emitted only if the value is in the whole-document number set (Q-W4). It means "printed, but not on this line", i.e. the value may belong to another line.
- **`raw_text` in the document:** NFKC, all whitespace removed, casefold, then a substring test. This is exactly `evals.scoring.grounded_lines`, so the PR 9 report's `raw_text_grounded` rate is already the false-alarm rate of this rule.
  - Fallback (Q-W3): if the whole string is not found, accept it when every newline-separated segment of `raw_text` is found. This covers a wrapped PDF row whose continuation sits on a later text line.
- **Checked against:** the original `document.text` (the text layer, the EML body), not the neutralized prompt text. An injection line the model copied in neutralized form (`&lt;document`) is flagged. That is harmless and arguably wanted.
- **Line types:** `charge` lines are checked like products. `comment` lines usually have only null numbers, so only their `raw_text` is checked.
- **Spreadsheets:** run as a **self-check**, like Q16 today. `raw_text` is the row's cells joined by code (`spreadsheet.py:240`), so it should never flag; a flag means a builder bug. The oracle test asserts zero.
- **Image-only:** skipped. (3) applies instead.
- **PDFs with a text layer:** every page is also sent as an image (`inputs/pdf.py:72-116`).
  - A value visible only in an image region (a stamp, a scanned page inside a text PDF) gets flagged. That is honest: it really isn't in the text layer.
  - A mixed PDF has text for the whole document once `MIN_TEXT_CHARS` is reached, so its scanned page's lines are flagged per line. A per-page `not_verified` marker is out of scope (Follow-up M1-MIXED-PDF, plus an eval case).
- **Known weakness, written in the docstring:** small numbers ground easily. `qty` 1 matches the printed line number "1". "Grounded in the line" means "printed in it", never "correct".

### D3. Consistency (2)
- **Division-free and exact:** compare `qty × unit_price` with `extended_price × p` (p = `price_per` or 1) inside `decimal.localcontext(prec=2*MAX_DIGITS+10)`. A non-terminating ÷ 100/1000 can't occur this way. Values over `MAX_DIGITS` digits, or with an exponent outside ±40, are skipped.
- **Line tolerance (Q-W5):** one unit in the last printed place of `extended_price`, at least 0.01, inclusive, scaled by p. This covers half-up, half-even and truncation.
- **Sign:** signed comparison. The credit truths use a negative `unit_price` × positive `qty` = negative `extended_price` (`pdf_credit_negative_amounts`: 1 × −14.35 = −14.35; lines sum to 62.62 = `order_total`).
- **Total (Q-W6):**
  - Sum `extended_price` over `product` and `charge` lines; `comment` lines are ignored.
  - Checked only if `order_total` is non-null, there is at least one product/charge line, and every product/charge line has a non-null `extended_price`. Otherwise it is skipped, with no warning.
  - Tolerance 0.01 inclusive. The printed line amounts should add up exactly.
- **Tax or freight printed only in the totals block** (not as a line) gives `order_total_mismatch`. We do not try to explain the difference: no inference, no advice.
- **Spreadsheets:** run fully. `price_per` is always null on sheets (M1-SHEET-PRICE-PER), so a sheet priced "/C" in a "Per" column now gets `extended_price_mismatch`. That is the first reviewer signal that Follow-up asks for.

### D4. Unverified marker (3) and check failures
- `not_verified_against_source` (path `document`) is added whenever the result is `extracted` and `grounding_checked` is False. That is image-only input or a grounding crash.
- "No warnings" can then never be read as "verified" from the warnings list alone, which is the `sec` L2 concern of PR 3, now visible in the stored JSON.
- A crash in check (1) or (2) adds `check_failed` at `checks.line_grounding` / `checks.consistency`.
- `ExtractionResult.grounding_checked` stays as it is.

### D5. Details and logs
- No `details` on the new codes, following the current rule: values only for spreadsheet warnings. The reviewer UI (M3) recomputes the expected amount from the extraction itself.
- Logs: nothing new beyond the existing `warning_count` (sheets). `extract_po` adds no value-bearing field.

### D6. Where the warnings surface
- `ExtractionResult.warnings` now, and the eval reports.
- No DB yet: PR 10 creates `extractions.warnings jsonb` and PR 14 stores them unchanged. A PR 14 test round-trips one of each new code (added to M1-SHEET-STORE's scope).
- **F4 (Q-W2):** in M4 these become typed flags with `severity`, using the same functions and tolerances, not a second implementation.

### D7. Evals
- **Metas come from the generator, not from hand edits:**
  - non-sheet cases: `check_consistency(truth)`, plus `not_verified_against_source` for the 7 image-only cases (`scan_pdf_clean_200dpi`, `scan_pdf_skewed_noisy`, `scan_pdf_two_page`, `scan_png_fax_bilevel`, `scan_png_screenshot`, `scan_jpg_low_contrast_stamp`, `scan_jpg_phone_photo`);
  - (1) on the truth is expected to give nothing: `test_every_text_value_of_the_truth_is_printed` already requires each truth `raw_text` to be printed;
  - sheets: `sheets.py:127` appends the checks' output on the oracle extraction (gap rows included, as today);
  - `generator_version` is bumped if `--check` requires it.
- **What changes in the eval set:**
  - `fixture_set_sha256` hashes name + source + `expected.json` + `meta.json` (`evals/cases.py:88-104`), so changed metas change it. `baseline.check_usable` then exits 24, and the baseline is rewritten by replay: zero cost, Q-PR7-11 precedent.
  - `scoring.py` (the diff and `Counts`) is **unchanged**, so `SCORING_VERSION` is unchanged.
  - `report.py` adds a per-code matched / missing / unexpected table, computed from `CaseScore.warnings` keys. It is report-only, never in `Counts` or the baseline.
- **Measurement on the 85 recordings (offline).** Each new-code warning on a recorded output is one of:
  - a false alarm: not expected from the truth, and the flagged fields scored correct;
  - a true catch: the flagged field scored wrong, or a line was extra;
  - an expected warning.

  This is done with a qa script in the scratchpad (not committed); the table goes in the PR body and `progress.md`. Tolerances change only with this evidence.

## Tasks (each ends green; tests first)

| # | Task | Owner | Files | Tests (written first) |
|---|---|---|---|---|
| T0 | Precondition: PR 9 merged into `m1/engine`. Record the "before" replay report: warning counts, `raw_text_grounded` per case. | qa | none | none |
| T1 | Codes + `checks.run_checks` + (3) wired into `extract_po` and `extract_spreadsheet`. | dev | `grounding.py` (Literal, public helpers), `checks.py`, `extract.py`, `spreadsheet.py` | image-only → one `not_verified_against_source`; text → none; grounding monkeypatched to raise → `not_verified` + calls kept; `failed` → none; sheet → none |
| T2 | (1) per-line grounding. | dev | `checks.py` | value on another line → `line_ungrounded`; value nowhere → only `ungrounded`; `$1,234.50` / `(5.00)` / `12.50/C` forms; null fields skipped; joined wrapped row (segment fallback); `raw_text` invented → `raw_text_not_found`; NFKC fullwidth digits; comment line; 40+ digit value; linear time on a 250 KB source × 200 lines |
| T3 | (2) consistency. | dev | `checks.py` | `/C` line (500 × 12.50 / 100 = 62.50) passes, the same with `price_per` null flags; half-cent rounding / truncation inside tolerance, 2 cents outside; credit line signed; any null → skip; total with a charge line; total skipped when one ext is null; `not_a_po` skipped; tax not as a line → `order_total_mismatch`; huge values skipped without `InvalidOperation` / `Overflow`; no float anywhere (AST or grep test) |
| T4 | Crash safety + order. | dev | `checks.py`, `extract.py`, `spreadsheet.py` | each check raising → `check_failed` at its path, `extracted`, calls intact, log has `error_type` only (marker value absent); fixed warning order |
| T5 | Generator metas + fixture tests. | dev (qa review) | `evals/generate/**`, `evals/fixtures/*/meta.json` (generated), `tests/evals/test_fixtures.py`, `test_oracle.py` | per texted case: (1) on truth with the real text == meta subset; (2) on truth == meta subset; image cases carry `not_verified`; oracle sheets equal meta; `generate --check` |
| T6 | Per-code warnings table in the report + README. | dev | `evals/report.py`, `evals/README.md` | report test with one of each code; no values for private cases (Q-PR7-10) |
| T7 | Measurement on the 85 recordings; tolerance adjustment only with the owner. | qa → chief | scratchpad script | table in the PR body |
| T8 | Baseline rewrite by replay; diff check. | dev + qa | `evals/baseline.json` | qa script: only `fixture_set_sha256` + warning counters differ; `--fail-on-regression` exits 0; recordings untouched |
| T9 | Reviews: qa hand-mutation pass (tolerance `>` vs `>=`, `price_per` default, skip rules, double-flag rule, order, crash path); `sec` on the diff (injection, DoS, logs). | qa, sec | none | gap tests for survivors |
| T10 | Docs. | chief | `docs/decisions/0016-extraction-consistency-checks.md` (Context / Decision / Consequences), ADR 0011 grounding note, `SPEC.md` §F4 note (if Q-W2), `docs/progress.md`, Follow-ups (M2/M4-PRICE-PER (c) done at extraction time; new M1-MIXED-PDF) | none |

Sizing: about 1.5 to 2 days. T1–T4 is about 6 h, T5–T6 about 3 h, T7–T8 about 2 h, plus reviews.

## Risks
- **R1 False alarms train reviewers to ignore flags.** Sources: `raw_text_not_found` on PDF reading order and wrapped rows; `order_total_mismatch` when tax or freight sits outside the lines. Mitigation: T7 measures each code on real model outputs before the tolerances are fixed. PR 9's `raw_text_grounded` rate gives an early read.
- **R2 Weak check, read as strong.** A document (or an injection) can print numbers that ground and add up. Passing proves "consistent with the printed page", never "true". The ADR and the M3 UI wording ("not found on this line", "doesn't add up") never say "verified". This is the `sec` focus, together with an attacker making (2) pass on a falsified line, which a reviewer must still see in the source.
- **R3 DoS / exceptions on hostile model output.** `DecimalString` has no digit cap. Mitigation: the digit and exponent caps, a local context, no division, and timing tests. A crash costs only `check_failed`, never the paid call.
- **R4 Meta churn breaks exact-list tests.** The generator is the single writer, the order is fixed, and the oracle and fixture tests are updated in the same task.
- **R5 Baseline rewrite hides a real regression.** Acceptance 8: everything except the warning counters must be byte-identical, or we stop.
- **R6 Scope creep into F4.** No severity, no DB, no UI in this PR.

## Open questions for the owner (each with a recommendation)
- **Q-W1 Timing.** **Recommend: after PR 9**, as a separate PR into `m1/engine`.
  - For: no model input changes, so nothing forces it before the record run. After PR 9 the 85 committed recordings let us measure each code's false-alarm rate offline at zero cost before fixing tolerances. It doesn't delay PR 9.
  - Against: metas change, so the PR 9 baseline is rewritten once (by replay, zero cost, guarded by acceptance 8). Doing it before PR 9 would avoid that rewrite but fix tolerances blind.
- **Q-W2 Relation to SPEC §F4 (touches SPEC).** **Recommend:**
  - these are M1 extraction warnings now;
  - M4's F4 rule "line total ≠ qty × unit price; header total ≠ sum of lines" **reuses** `check_consistency` and its tolerances, adding `severity` and display;
  - SPEC §F4 gets a one-line note "computed at extraction since M1 (ADR 0016), `price_per` respected";
  - F4's line check is per `price_per`, which also closes M2/M4-PRICE-PER (c) at the extraction level. Item (d), never auto-applying `price_per`, stays.
- **Q-W3 `raw_text` match rule.** **Recommend:** folded whole-string substring, falling back to "every newline segment found". The final choice is confirmed by T7. Alternative: whole string only (stricter, more alarms on wrapped rows).
- **Q-W4 Double flags.** **Recommend:** `line_ungrounded` only when the value is printed elsewhere in the document; a value printed nowhere keeps only `ungrounded`.
- **Q-W5 Line tolerance and sign.** **Recommend:**
  - one unit in the last printed place of `extended_price`, minimum $0.01, inclusive, scaled by `price_per`;
  - total tolerance $0.01;
  - signed comparison;
  - revisit only with T7 evidence.
- **Q-W6 Which lines count toward the total.** **Recommend:** product + charge, comment ignored; skip the total check when any product/charge line has a null `extended_price`; keep the warning when tax or freight are printed outside the lines (F4 flags that case anyway).
- **Q-W7 Spreadsheets.** **Recommend:** (1) as a self-check (should never fire), (2) in full. It surfaces M1-SHEET-PRICE-PER cases as `extended_price_mismatch`.
- **Q-W8 Names, paths, details.** **Recommend:**
  - `raw_text_not_found` (`lines.<i>.raw_text`);
  - `line_ungrounded` (`lines.<i>.<field>`);
  - `extended_price_mismatch` (`lines.<i>.extended_price`);
  - `order_total_mismatch` (`header.order_total`);
  - `not_verified_against_source` (`document`, also on a grounding crash);
  - `check_failed` (`checks.<name>`);
  - no `details`, no values in logs.
- **Q-W9 Extra `price_per` checks from M2/M4-PRICE-PER (a)/(b)** (a warning on every non-null `price_per`; `raw_text` must contain "/C", "/M" or N). **Recommend: not in this PR.** One concern per PR; this can be a small follow-up on the same `checks.py`.
- **Q-W10 Mixed PDFs** (text pages plus scanned pages). **Recommend:** Follow-up M1-MIXED-PDF (a per-page text-layer flag plus an eval case). Not in this PR: it needs a fixture, so another meta/baseline change.
- **Q-W11 One PR or split.** **Recommend one PR.** The metas and the baseline then change once. The three checks share `checks.py`, the crash pattern and the eval plumbing. A split ((3) alone first) would rewrite the baseline twice for little review gain.
