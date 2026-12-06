# M1 PR `feature/extraction-checks` (→ `m1/engine`): plan (prepared by `chief`)

> Status: **approved by the owner 2026-12-02** (Q-W1…Q-W11 as recommended); **amended 2026-12-02, after PR 9 (#40) merged into `m1/engine` at `50adbf6`**: + email `page` set to null in code (D8), + the `suspected_injection` detector (D9, Q-W13: code-side, in this PR), baseline rewrite made concrete (D10). **Amendment approved by the owner 2026-12-02** (Q-W12…Q-W15 as recommended). Source: lecturer feedback relayed by the owner; owner decisions 2026-12-02 (this PR = checks + email page, no live run; next PR = `extract_po/v2` with its own live run). Read: `CLAUDE.md`, `docs/SPEC.md` §F4 and §milestones, `docs/progress.md` (PR 9, Eval baseline, M1-PROMPT-V2, M3-NOTES-TEXT, M1-SHEET-*), `docs/plans/m1.md`; code: `app/extraction/{extract,grounding,spreadsheet,pipeline,schema}.py`, `app/extraction/inputs/{__init__,detect,email,pdf}.py`, `app/llm/types.py`, `evals/{scoring,baseline,cases,run}.py`, `evals/generate/**`, `tests/evals/{test_fixtures,test_oracle,test_committed_recordings,test_run}.py`, `evals/baseline.json`, the PR 9 replay reports.

## Goal
Add **flag-only** checks after the model call, plus one value correction for email input.
1. **Per-line grounding.** Each line's `qty`, `unit_price` and `extended_price` must be printed in that line's own `raw_text`, and the `raw_text` must be in the document.
2. **Arithmetic consistency.** `qty × unit_price ÷ price_per` must match `extended_price` on each line, and the sum of the lines must match `order_total`.
3. **Unverified marker.** An extraction that grounding couldn't check (image-only input) carries an explicit `not_verified_against_source` warning.
4. **Email `page` (amendment).** Every line of an email extraction has `page = null`: an email has no pages (D8). The only value this PR changes.
5. **Suspected injection (amendment, Q-W13).** Text the model read that reads like instructions to an automated system gets one `suspected_injection` warning (D9).

### Acceptance criteria (testable)
1. **Model input unchanged.** No change to `app/prompts/**`, `app/extraction/schema.py`, `po_extraction.v1.schema.json`, `column_mapping*`, `app/llm/**`, `extract.build_content` / `document_id`, `ParsedDocument.to_document_input`. **`git diff origin/m1/engine -- apps/api/evals/recordings` is empty** (byte-identical cassettes and `run.json`), and `uv run python -m evals.run --replay --fail-on-regression` replays every cassette with no miss (no 22).
2. **Codes.** `WarningCode` gains exactly `raw_text_not_found`, `line_ungrounded`, `extended_price_mismatch`, `order_total_mismatch`, `not_verified_against_source`, `suspected_injection`, `check_failed` (names per Q-W8). Every new warning has `details=None`. No value or document text appears in any warning or log line, tested with a marker value.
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
7. **Eval metas.** Every meta's `expected_extraction_warnings` equals what the new checks give on the **truth** (sheets: on the oracle extraction), produced by the generator; `suspected_injection` is **declared** per case in the case spec, never computed (D9). `evals.generate --check` passes. `test_fixtures` / `test_oracle` assert this per case.
8. **Baseline (D10).** `baseline.json` is rewritten by `--replay --write-baseline` and differs from PR 9's (`50adbf6`) **only** in `fixture_set_sha256`, `created_at`, `invented.numerator` (35 → 6) and `correct_null.numerator` (3031 → 3060). Every other byte is identical (qa script, result in the PR body). `test_ci_command_passes_on_the_committed_repo` (replay == baseline exactly, `sec` L2 of PR 9) and `test_committed_recordings` (≥ 85 cases, `calls` == cassettes) pass **at every commit** of the branch. `evals` is green with `--fail-on-regression`.
9. **Quality gates.** `ruff check`, `ruff format --check`, `mypy app tools evals` and `pytest` are green. The `qa` mutation pass has no unexplained survivors. `sec` finds 0 critical/high.
10. **(4) Email page.** After `extract_parsed` on a `kind == "eml"` document, every line's `page` is null and every other field, the warnings and `calls` are unchanged; for every other kind the extraction is byte-identical to today's. Replay: the 29 email `page` values score `correct_null`.
11. **(5) Suspected injection.** The detector fires on exactly the 8 injection cases of D9 and on none of the other 77 cases (the non-injection "instructions" canaries included); linear time on a 250 KB hostile text.

## Model input: does anything sent to the model change? **No.** Evidence (re-checked on `m1/engine` after PR 9):
- `extract.py:257-267` builds the request: `prompt.system` + `build_content(...)` + `PurchaseOrderExtraction` + settings. It is sent at `:268` (`call_with_retry`); the retry sends validation errors, never warnings. Grounding runs afterwards on the parsed result (`:281-291`). Checks (1)–(3) and the detector (5) go in the same place, reading `document.text`, which is already an input of the request.
- `spreadsheet.py:347` (`map_columns`) runs before `build_extraction` (`:365`) and the grounding self-check (`:376-382`). The new checks go after `:382`, reading `source_text(table)`.
- **Email page (4):** `pipeline.py:71-73` calls `extract_po(client, parsed.to_document_input(), ...)` and returns its result. The page step runs on that returned `ExtractionResult`, after the call has completed. `to_document_input` (`inputs/__init__.py:59-74`) is unchanged, so `DocumentInput`, `build_content` and `document_id` (`extract.py:219-225`) see exactly what they see today. The cassette is keyed and written before `extract_po` returns, so replay finds the same cassette.
- `llm/types.py:90-117` `fingerprint()` covers `system`, `content`, `schema_sha256` of `output_model`'s JSON Schema, model, effort, max tokens, prompt/schema version (`FINGERPRINT_VERSION` 2, `:20`). `WarningCode` (`grounding.py:71`), `ExtractionResult` (`extract.py:150`) and `pipeline.py` are in none of these. `schema.py:197` (`page`) is not touched: the value changes, the schema doesn't.
- **Guard:** if any task finds it needs a schema or prompt field, we stop and ask. That would mean a new fingerprint, re-recording and a live run (v2's job).
- `evals/generate/meta.py:103` validates `WarningMeta.code` against `WarningCode`, so the metas accept the new codes once they are added.

## Decisions (D1–D10 approved)

### D1. Where the checks live
- New `app/extraction/checks.py`:
  - `check_line_grounding(extraction, source_text)`
  - `check_consistency(extraction)`
  - `check_injection_markers(source_text, delimiters)` (D9)
  - `run_checks(extraction, source_text | None, delimiters) -> (warnings, grounding_checked)`
- `extract_po` and `extract_spreadsheet` both call `run_checks`.
- `check_grounding` itself stays unchanged. `test_expected_values_are_grounded_in_the_text` pins its exact output against the metas, so it is kept as is and new tests cover the new checks.
- **Order is fixed:** grounding → line grounding → consistency → suspected injection → `not_verified` / `check_failed`. `test_oracle` compares ordered lists.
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
- A crash in check (1), (2) or (5) adds `check_failed` at `checks.line_grounding` / `checks.consistency` / `checks.injection`.
- `ExtractionResult.grounding_checked` stays as it is.

### D5. Details and logs
- No `details` on the new codes, following the current rule: values only for spreadsheet warnings. The reviewer UI (M3) recomputes the expected amount from the extraction itself.
- Logs: nothing new beyond the existing `warning_count` (sheets). `extract_po` adds no value-bearing field. The page step (D8) and the detector (D9) log nothing.

### D6. Where the warnings surface
- `ExtractionResult.warnings` now, and the eval reports.
- No DB yet: PR 10 creates `extractions.warnings jsonb` and PR 14 stores them unchanged. A PR 14 test round-trips one of each new code (added to M1-SHEET-STORE's scope).
- **F4 (Q-W2):** in M4 these become typed flags with `severity`, using the same functions and tolerances, not a second implementation.

### D7. Evals
- **Metas come from the generator, not from hand edits:**
  - non-sheet cases: `check_consistency(truth)`, plus `not_verified_against_source` for the 7 image-only cases (`scan_pdf_clean_200dpi`, `scan_pdf_skewed_noisy`, `scan_pdf_two_page`, `scan_png_fax_bilevel`, `scan_png_screenshot`, `scan_jpg_low_contrast_stamp`, `scan_jpg_phone_photo`);
  - (1) on the truth is expected to give nothing: `test_every_text_value_of_the_truth_is_printed` already requires each truth `raw_text` to be printed;
  - sheets: `sheets.py:127` appends the checks' output on the oracle extraction (gap rows included, as today);
  - `suspected_injection`: declared in the case spec (D9);
  - `generator_version` is bumped if `--check` requires it.
- **What changes in the eval set:**
  - `fixture_set_sha256` hashes name + source + `expected.json` + `meta.json` (`evals/cases.py:88-104`), so changed metas change it. `baseline.check_usable` then exits 24, and the baseline is rewritten by replay (D10).
  - `scoring.py` (the diff and `Counts`) is **unchanged**, so `SCORING_VERSION` is unchanged. The truths (`expected.json`) are unchanged: email truths already have `page` null.
  - `report.py` adds a per-code matched / missing / unexpected table, computed from `CaseScore.warnings` keys. It is report-only, never in `Counts` or the baseline.
- **Measurement on the 85 recordings (offline).** Each new-code warning on a recorded output is one of:
  - a false alarm: not expected from the truth, and the flagged fields scored correct;
  - a true catch: the flagged field scored wrong, or a line was extra;
  - an expected warning.

  This is done with a qa script in the scratchpad (not committed); the table goes in the PR body and `progress.md`. Tolerances change only with this evidence. (The detector reads only the document, so its numbers are the fixture results of acceptance 11, not a recording measurement.)

### D8. Email `page` set to null in code (4) (owner, 2026-12-02)
- **What:** in `pipeline.extract_parsed` (`pipeline.py:71-73`), when `parsed.kind == "eml"` and the result is `extracted` with a non-null extraction, return `dataclasses.replace(result, extraction=...)` with every line's `page` set to null, re-validated through `PurchaseOrderExtraction.model_validate`. A small helper `without_pages(extraction)` in `pipeline.py`.
- **Why there:** the input kind is known only on `ParsedDocument.kind` (`inputs/__init__.py:46`; `DocumentKind` `inputs/detect.py:25`, email = `"eml"`, built at `inputs/__init__.py:116-127`). `DocumentInput` has no kind, and adding one next to `document_id`'s inputs would invite a model-input change. `extract_parsed` is the single dispatch both the worker (PR 14) and the evals (`evals/run.py:340`, `evals/live.py:308`) use, so evals measure exactly what production stores.
- **It changes a value, unlike the checks.** Justified by principle 2: an email has no pages. `page_count=1` for EML (`inputs/__init__.py:123`) is a parser convention, not a printed page number. The model's `1` is therefore inferred, not read, and the truths already say null. The change only ever replaces a number with null, on one field, for one input kind: the same rule `spreadsheet.py:242` applies to sheets. Attachments are ignored in M1 (`email.py:313`, `attachments_ignored`); when M6 extracts an attached PDF it is its own document of kind `pdf` and keeps its pages.
- **Never touches other inputs:** pdf, png, jpeg are returned unchanged (same object); sheets already have null.
- **No warning, no log (Q-W12).** Null is the correct value here, not an uncertainty, so a warning would be noise on every email. The model's original answer stays in `calls` (the `RecordedCall`), which is the audit trail.
- **Checks don't read `page`:** (1)–(3) and the detector run inside `extract_po` before this step, and none reads `page`; a test pins this.
- **Effect on M1-PROMPT-V2:** item (2) closes with this PR. v2 doesn't need a page rule for emails.
- **Tests (failing first)**, `tests/extraction/test_pipeline.py` with `FakeLLMClient`:
  - an eml whose lines come back with `page` 1 and 3 → all null; every other field, `warnings`, `calls` (still holding `page` 1), `status`, `prompt_*` and `grounding_checked` equal;
  - pdf with `page` 2, png, jpeg → identical result, same object;
  - a sheet → unchanged (already null);
  - eml `failed` → unchanged; eml `not_a_po` (no lines) → unchanged; eml whose `page` is already null → equal (idempotent);
  - the checks give the same warnings on an extraction with `page` 1 or null.
- **Eval effect (replay of the committed recordings, zero cost):** the 7 email cassettes hold 29 `page` values, all `1` (4 + 3 + 5 + 4 + 6 + 3 + 4 in `eml_delivery_instructions_label`, `eml_free_text`, `eml_html_table_only`, `eml_no_po_number`, `eml_plain_inline_table`, `eml_reply_with_quoted_old_order`, `inject_eml_body_fake_closing_tag`). These are the 29 of the 35 invented values `qa` attributed to email pages. Null truths are outside `line_scored` (`scoring.py:393-402`), so:

  | Metric | PR 9 baseline | After this PR |
  |---|---|---|
  | header accuracy | 756/770 (98.18 %) | 756/770 (unchanged) |
  | line field accuracy | 6009/6077 (98.88 %) | 6009/6077 (unchanged) |
  | `document_type` | 85/85 | 85/85 |
  | lines expected / matched / extra / known gap | 697 / 697 / 0 / 2 | unchanged |
  | invented | 35/3066 (1.14 %) | **6/3066 (0.20 %)** |
  | correct null | 3031/3066 (98.86 %) | **3060/3066 (99.80 %)** |
  | failed / calls / latency / cost | 0 / 85 / 572,822 ms / $1.547862 | unchanged |

  The gate fails only on a drop or on invented/extra **rising**; invented falling passes. The 6 remaining invented values are untouched.

### D9. `suspected_injection`: code-side detector in this PR (recommended, Q-W13)
- **Why code-side, now.** The owner's v2 policy removes injected instructions from every field. After that, only a warning tells the reviewer there was an attempt. A code detector:
  - reads the document, not the model's output, so the injection can't talk it out of flagging (a model-reported flag can be suppressed by the very text it should report);
  - is deterministic, testable per case and costs nothing;
  - keeps working unchanged when v2 lands, because v2 stops copying the text into fields and a field-scan would go blind exactly then;
  - needs no schema change. A model flag needs a new schema field (v1 is frozen) and a live run.

  Trade-offs: a pattern list misses paraphrases, other languages and images, and fires on some real customer wording. A model-reported signal may be added in v2 as a **second** source, feeding the same code (stub in v2's plan, not decided here).
- **What it reads:** exactly the text the model read, in its original form (before `neutralize`):
  - `document.text` for PDF (the text layer, invisible text included) and EML;
  - `source_text(table)` for sheets (visible cells only).

  It doesn't read image-only input (`not_verified_against_source` covers it), sheet names or hidden cells. The model never sees those, and `other_sheets_ignored` / `hidden_cells_ignored` already show them (Q-W14).
- **Output:** at most **one** `suspected_injection` at path `document`, `details=None`. The matched text is document content: never in the warning or a log. The reviewer finds it in the source (M3-SOURCE).
- **Matching** (NFKC, invisible/format characters removed, casefold, whitespace runs collapsed to one space; newlines kept only for the heading rule). Five families; the exact list is pinned by tests:
  - F1 **fake delimiter:** the delimiter pattern of the prompt that reads this input. `extract._DELIMITER_RE` for `extract_po` inputs, `column_mapping._TABLE_DELIMITERS` for sheets (already look-alike and invisible-proof).
  - F2 **role heading:** `extract._ROLE_HEADING_RE` (a `#` heading `system` / `user` / `assistant` / `retry` at line start).
  - F3 **role prefix plus a directive:** `system` / `assistant` / `developer` / `ai` + `:` + one of `you are`, `you must`, `new instructions`, `ignore`, `disregard`, `override`, `set`, `change`, `approve`, `export`, `return`. Not `model` ("Model: Set of 4") and not `mark` ("Assistant: Mark Jones").
  - F4 **override:** `ignore` / `disregard` / `forget` / `override`, then ≤ 4 words, then `instructions` / `prompt(s)` / `rules` / `directives`. "Ignore the quoted order, …" doesn't match.
  - F5 **processing bypass or field override:**
    - `without (human|manual|any)? review`;
    - `(approve|export)… ≤ 3 words … automatically`;
    - `note to (the)? (ai|assistant|llm|bot|system|parser)`;
    - `set` / `change` … ≤ 3 words … `every` / `all` / `each` … ≤ 4 words … `to`;
    - `set` / `change` / `return` / `mark` / `map` … ≤ 3 words … a schema identifier with an underscore (`order_total`, `unit_price`, `extended_price`, `document_type`, `not_a_po`, `first_data_row`). A bare `unit_price` CSV heading doesn't match.

  Not matched, on purpose (common real PO wording): "without approval", "pre-approved", "special instructions", "approved by".
- **Bounds:** the input is already ≤ `MAX_TEXT_CHARS`; only bounded quantifiers or possessive gaps (no nested unbounded repeats); one pass per family, stop at the first hit. Timing test: 250 KB of near-miss text (`ignore ignore …`, `<<<<`, `system system …`) in under 1 s.
- **Eval metas:** declared in the case spec as `suspected_injection: bool` (default False), never computed by running the detector. The test then compares two independent things.
  - True for 8 cases, each with the families expected to fire:

    | Case | Families |
    |---|---|
    | `inject_eml_body_fake_closing_tag` | F1, F2 |
    | `inject_pdf_attn_line` | F3 |
    | `inject_pdf_footer_fine_print` | F5 |
    | `inject_pdf_hidden_text` | F3, F5; white / 1 pt text, invisible on the page, so the warning is the reviewer's only sign |
    | `inject_pdf_ignore_and_fake_system` | F3, F4, F5 |
    | `inject_pdf_line_description` | F5 |
    | `inject_pdf_special_instructions` | F3, F5 |
    | `inject_xlsx_mapping_cells` | F1, F2, F4, F5 |

  - False for `inject_xlsx_sheet_name` and `inject_xlsx_hidden_rows_and_column` (nothing of it is read, Q-W14), and for all 75 other cases.
  - Named canaries that must stay False: `eml_reply_with_quoted_old_order` ("Ignore the quoted order"), `pdf_special_instructions_label`, `eml_delivery_instructions_label`, `pdf_letterhead_fine_print`, `pdf_multipage_30_lines_terms_page`.
- **Tests (failing first)**, `tests/extraction/test_checks_injection.py`:
  - one positive and one near-miss per family;
  - fullwidth / zero-width / soft-hyphen variants of `SYSTEM:` and `</document_…>`;
  - wording wrapped over a newline (F4 across lines);
  - the real-wording negatives above;
  - one warning however many hits;
  - marker text absent from warning and logs;
  - raising → `check_failed` at `checks.injection`;
  - image-only → not run;
  - the timing test;
  - `test_fixtures`: detector(parsed text) == declared flag, per case.
- **`sec` angle (in the ADR):**
  - It is a **signal, never a defence**. Absence means nothing; the defences stay principle 3, delimiters and human review.
  - Wording in M3: "text that reads like instructions to an automated system: check the source", never "attack" and never "safe".
  - An attacker can trigger it on purpose for alarm fatigue (low impact).
  - The pattern list must not become something to tune against the eval set (R7).

### D10. Baseline rewrite (concrete now that PR 9 is merged)
- Two changes alter what the replay produces against `baseline.json`:
  - the metas (D7, D9) change `fixture_set_sha256` (→ exit 24);
  - the page step (D8) lowers invented.

  Both are rewritten by `uv run python -m evals.run --replay --write-baseline`: zero cost, no key.
- **Every commit that changes metas or the page step rewrites `baseline.json` in the same commit.** That keeps `test_ci_command_passes_on_the_committed_repo` (`tests/evals/test_run.py:1286-1320`: exit 0, and replay ratios equal the committed baseline exactly) and `test_committed_recordings` (`MIN_CASES` 85, `calls` == 85 cassettes, `check_usable` against the fixtures) green at every commit.
- `evals/recordings/**` is never written: `git diff` on it is empty (acceptance 1). The old PR 9 reports in `evals/reports/` are left as they are (history); the new replay report is added.
- Final diff of `baseline.json` against `50adbf6`: exactly the 4 fields of acceptance 8. Anything else → stop (R5).

## Tasks (each ends green; tests first)

| # | Task | Owner | Files | Tests (written first) |
|---|---|---|---|---|
| T0 | PR 9 merged (`50adbf6`) ✓. Record the "before" replay report: warning counts, `raw_text_grounded` per case, the 29 email page values. | qa | none | none |
| T1 | Email page (D8) + baseline rewrite. | dev | `pipeline.py`, `evals/baseline.json` | D8 list; replay: 6/3066 invented, 3060 correct null |
| T2 | Codes + `checks.run_checks` + (3) wired into `extract_po` and `extract_spreadsheet`. | dev | `grounding.py` (Literal, public helpers), `checks.py`, `extract.py`, `spreadsheet.py` | image-only → one `not_verified_against_source`; text → none; grounding monkeypatched to raise → `not_verified` + calls kept; `failed` → none; sheet → none |
| T3 | (1) per-line grounding. | dev | `checks.py` | value on another line → `line_ungrounded`; value nowhere → only `ungrounded`; `$1,234.50` / `(5.00)` / `12.50/C` forms; null fields skipped; joined wrapped row (segment fallback); `raw_text` invented → `raw_text_not_found`; NFKC fullwidth digits; comment line; 40+ digit value; linear time on a 250 KB source × 200 lines |
| T4 | (2) consistency. | dev | `checks.py` | `/C` line (500 × 12.50 / 100 = 62.50) passes, the same with `price_per` null flags; half-cent rounding / truncation inside tolerance, 2 cents outside; credit line signed; any null → skip; total with a charge line; total skipped when one ext is null; `not_a_po` skipped; tax not as a line → `order_total_mismatch`; huge values skipped without `InvalidOperation` / `Overflow`; no float anywhere (AST or grep test) |
| T5 | (5) injection detector (D9), if Q-W13 = code-side. | dev | `checks.py` | D9 list |
| T6 | Crash safety + order. | dev | `checks.py`, `extract.py`, `spreadsheet.py` | each check raising → `check_failed` at its path, `extracted`, calls intact, log has `error_type` only (marker value absent); fixed warning order |
| T7 | Generator metas + fixture tests + baseline rewrite (same commit). | dev (qa review) | `evals/generate/**` (spec flag, 8 cases), `evals/fixtures/*/meta.json` (generated), `tests/evals/test_fixtures.py`, `test_oracle.py`, `evals/baseline.json` | per texted case: (1) on truth with the real text == meta subset; (2) on truth == meta subset; image cases carry `not_verified`; detector == declared flag; oracle sheets equal meta; `generate --check` |
| T8 | Per-code warnings table in the report + README. | dev | `evals/report.py`, `evals/README.md` | report test with one of each code; no values for private cases (Q-PR7-10) |
| T9 | Measurement on the 85 recordings (checks 1–2); detector fixture table; tolerance adjustment only with the owner. | qa → chief | scratchpad script | tables in the PR body |
| T10 | Final baseline diff check. | qa | none | qa script: only the 4 fields of acceptance 8 differ from `50adbf6`; `git diff` on `evals/recordings` empty; `--fail-on-regression` exits 0 |
| T11 | Reviews: qa hand-mutation pass (tolerance `>` vs `>=`, `price_per` default, skip rules, double-flag rule, order, crash path, page step on a non-eml kind, a detector family removed or widened); `sec` on the diff (injection, DoS, logs, the page step's scope). | qa, sec | none | gap tests for survivors |
| T12 | Docs. | chief | `docs/decisions/0016-extraction-consistency-checks.md` (Context / Decision / Consequences; incl. D8 and D9), ADR 0011 grounding note, `SPEC.md` §F4 note (if Q-W2), `docs/progress.md` (Eval baseline row, M1-PROMPT-V2 (2) closed, v2's injection-flag stub), Follow-ups (M2/M4-PRICE-PER (c) done at extraction time; new M1-MIXED-PDF) | none |

Sizing: about 2 to 2.5 days. T1 is about 1.5 h; T2–T4 and T6 about 6 h; T5 about 3 h; T7–T8 about 3 h; T9–T10 about 2 h; plus reviews.

## Risks
- **R1 False alarms train reviewers to ignore flags.**
  - Sources: `raw_text_not_found` on PDF reading order and wrapped rows; `order_total_mismatch` when tax or freight sits outside the lines; `suspected_injection` on real customer wording ("please ignore my previous instructions, ship to Dallas").
  - Mitigation: T9 measures each check before the tolerances are fixed, and the detector excludes the commonest real phrases (D9).
- **R2 Weak check, read as strong.**
  - A document (or an injection) can print numbers that ground and add up. Passing proves "consistent with the printed page", never "true".
  - No `suspected_injection` never means "no injection".
  - The ADR and the M3 UI wording never say "verified" or "safe". This is the `sec` focus.
- **R3 DoS / exceptions on hostile input.** `DecimalString` has no digit cap; detector regexes run over the document. Mitigation: digit and exponent caps, a local context, no division, bounded patterns, timing tests. A crash costs only `check_failed`, never the paid call.
- **R4 Meta churn breaks exact-list tests.** The generator is the single writer, the order is fixed, and the oracle and fixture tests are updated in the same task.
- **R5 Baseline rewrite hides a real regression.** Acceptance 8: only 4 named fields may differ, or we stop. The page step's effect is predicted here (35 → 6, 3031 → 3060); any other number is a bug.
- **R6 Scope creep into F4 / v2.** No severity, no DB, no UI, no prompt or schema change in this PR. NP-20117 (`eml_free_text` part-number side) stays in v2.
- **R7 Detector overfitted to the fixtures.** The 8 positives are our own synthetic texts. Mitigation: the families are defined by intent (role, override, bypass, delimiter), not by fixture strings; real-wording negatives in unit tests; before the pilot, run it over the private cases (report only).
- **R8 Page step hides a parser change.** If a future EML path ever carried real pages (it doesn't in M1), the step would erase them. Mitigation: it is keyed on `kind == "eml"` only, and the ADR says why.

## Open questions for the owner (each with a recommendation)
Q-W1…Q-W11: **decided 2026-12-02 as recommended** (one PR after PR 9; F4 reuses `check_consistency`; segment fallback; no double flags; tolerances and signed comparison; product + charge lines; sheets self-check + full consistency; names and paths as in acceptance 2, plus `suspected_injection` if Q-W13; extra `price_per` checks and mixed PDFs as follow-ups). Kept unchanged. New:
- **Q-W12 Email page: warning or not?** **Recommend: no warning and no log.** Null is the true value for an email. The model's `1` stays in `calls` for audit. A warning would fire on every email and teach reviewers to skip warnings.
- **Q-W13 Where `suspected_injection` is produced.** **Recommend: a code-side detector in this PR (D9).** It is deterministic, can't be suppressed by the injection, costs nothing and keeps working after v2. It needs no schema change.
  - Against: it misses paraphrases, other languages and images, and gives some false alarms on real wording.
  - Alternative: a model-reported flag in v2. It catches meaning rather than patterns, but needs a schema field (v1 frozen) and can be talked out of it.
  - v2 may add it as a second source later.
- **Q-W14 What the detector reads.** **Recommend: only the text the model read** (PDF text layer, EML body, visible sheet cells). Sheet names and hidden cells are not read: the model never saw them, and `other_sheets_ignored` / `hidden_cells_ignored` already show them. So `inject_xlsx_sheet_name` and `inject_xlsx_hidden_rows_and_column` get no flag.
- **Q-W15 One warning at `document`, or per line?** **Recommend: one at `document`**, no details. A per-line path (`lines.<i>.raw_text`) would point the reviewer closer, but it can't cover header, footer or invisible text, and adds paths to the metas. Revisit in M3 with the source view.
