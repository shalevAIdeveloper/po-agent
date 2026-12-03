"""Flag-only checks after the model call (docs/plans/m1-extraction-checks.md, D1-D5, D9).

Run by `extract_po` and `extract_spreadsheet` on an extracted result, in a fixed order:
1. grounding (Q16, `grounding.check_grounding`): text inputs only;
2. line grounding (`check_line_grounding`): text inputs only;
3. consistency (`check_consistency`): every extracted purchase order;
4. suspected injection (`check_injection_markers`): text inputs only, one warning at most;
5. not verified: an extraction whose grounding didn't run (image-only input, or the check
   crashed) gets one `not_verified_against_source` at `document`, so "no warnings" can
   never be read as "verified" from the warnings alone (`sec` L2 of PR 3);
6. `check_failed` at `checks.<name>` for each of the checks after grounding that crashed.

No check changes a value; none adds details; none logs a value or document text. Each
runs inside its own `try`: a crash costs a warning, never the paid call (`sec` M1).

Passing every check means "consistent with the printed text", never "correct": a
document (or an injection) can print numbers that ground and add up. And no
`suspected_injection` never means "no injection".
"""

import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext
from typing import Final

import structlog

from app.extraction.grounding import (
    MAX_DIGITS,
    ExtractionWarning,
    SourceIndex,
    check_grounding,
    fold,
    index_source,
    nfkc,
    normalize_text,
    numbers,
    too_long,
)
from app.extraction.schema import (
    PurchaseOrderExtraction,
    PurchaseOrderHeader,
    PurchaseOrderLine,
)

log = structlog.get_logger("app.extraction")

DOCUMENT_PATH: Final = "document"
_LINE_NUMBERS: Final = ("qty", "unit_price", "extended_price")


@dataclass(frozen=True, slots=True)
class InjectionMarkers:
    """The delimiter and role-heading patterns of the prompt that reads this input
    (`extract` for `extract_po`, `column_mapping` for sheets): passed in, so this module
    doesn't import the extractors that call it."""

    delimiters: re.Pattern[str]
    role_heading: re.Pattern[str]


# --- (1) line grounding ---------------------------------------------------------------


def _raw_text_found(raw_text: str, folded_source: str) -> bool:
    """Whitespace-insensitive substring (as `evals.scoring.grounded_lines`); a row wrapped
    over text lines is found when each of its non-blank lines is (Q-W3)."""
    if fold(raw_text) in folded_source:
        return True
    segments = [fold(segment) for segment in raw_text.split("\n")]
    segments = [segment for segment in segments if segment]
    return len(segments) > 1 and all(segment in folded_source for segment in segments)


def check_line_grounding(
    extraction: PurchaseOrderExtraction, source_text: str | SourceIndex
) -> tuple[ExtractionWarning, ...]:
    """Each line's raw_text is in the source; its qty / unit_price / extended_price are
    printed in its own raw_text (by value, as grounding reads numbers; `price_per` is not
    checked, Q16).

    - `raw_text_not_found` at `lines.<i>.raw_text`: the raw_text isn't in the source.
    - `line_ungrounded` at `lines.<i>.<field>`: the value is printed in the document, but
      not in this line's raw_text (it may belong to another line). A value printed
      nowhere is grounding's `ungrounded` only, never flagged twice (Q-W4).

    Weak by nature: a small number grounds easily (qty 1 matches the printed line number
    "1"), so "grounded in its line" means "printed in it", never "correct".
    """
    source = source_text if isinstance(source_text, SourceIndex) else index_source(source_text)
    folded_source, printed = source.folded, source.numbers
    warnings: list[ExtractionWarning] = []
    for index, line in enumerate(extraction.lines):
        if not _raw_text_found(line.raw_text, folded_source):
            warnings.append(
                ExtractionWarning(code="raw_text_not_found", path=f"lines.{index}.raw_text")
            )
        in_line: set[Decimal] | None = None
        for field in _LINE_NUMBERS:
            value: Decimal | None = getattr(line, field)
            if value is None or too_long(value):
                continue
            magnitude = value.copy_abs()
            if magnitude not in printed:
                continue  # grounding's `ungrounded`
            if in_line is None:
                in_line = numbers(line.raw_text)
            if magnitude not in in_line:
                warnings.append(
                    ExtractionWarning(code="line_ungrounded", path=f"lines.{index}.{field}")
                )
    return tuple(warnings)


# --- (2) consistency ------------------------------------------------------------------

# A value is used only within these bounds (`DecimalString` itself has no digit cap).
MAX_EXPONENT: Final = 40
# Exact for every product, difference and sum of values within the bounds (a product
# spans at most 2 x (MAX_DIGITS + 2 x MAX_EXPONENT) digits); Inexact is trapped anyway,
# so a rounding could only ever be a `check_failed`, never a wrong flag.
_PRECISION: Final = 4 * (MAX_DIGITS + 2 * MAX_EXPONENT) + 10
CENT: Final = Decimal("0.01")
_SUMMED: Final = frozenset({"product", "charge"})


def _exponent(value: Decimal) -> int | None:
    """The value's exponent, or None if the value is out of bounds (never computed with)."""
    exponent = value.as_tuple().exponent
    if not isinstance(exponent, int) or not -MAX_EXPONENT <= exponent <= MAX_EXPONENT:
        return None
    return None if too_long(value) else exponent


def _line_mismatch(line: PurchaseOrderLine) -> bool:
    qty, price, ext = line.qty, line.unit_price, line.extended_price
    if qty is None or price is None or ext is None:
        return False
    exponent = _exponent(ext)
    if exponent is None or _exponent(qty) is None or _exponent(price) is None:
        return False
    per = line.price_per if line.price_per is not None else Decimal(1)
    # One unit in the last printed place of extended_price, at least a cent (Q-W5).
    tolerance = max(Decimal(1).scaleb(exponent), CENT)
    # Division-free: qty x unit_price against extended_price x price_per, signed.
    return abs(qty * price - ext * per) > tolerance * per


def _total_mismatch(extraction: PurchaseOrderExtraction) -> bool:
    total = extraction.header.order_total
    amounts = [line.extended_price for line in extraction.lines if line.line_type in _SUMMED]
    if total is None or not amounts:
        return False
    present = [amount for amount in amounts if amount is not None]
    if len(present) != len(amounts) or any(_exponent(v) is None for v in (total, *present)):
        return False
    return abs(sum(present, Decimal(0)) - total) > CENT


def check_consistency(extraction: PurchaseOrderExtraction) -> tuple[ExtractionWarning, ...]:
    """Decimal arithmetic only, never a float, never a division (D3).

    - `extended_price_mismatch` at `lines.<i>.extended_price` when
      |qty x unit_price - extended_price x p| > tol x p, p = price_per or 1, tol one unit
      in the last printed place of extended_price, at least 0.01 (inclusive);
    - `order_total_mismatch` at `header.order_total` when the extended prices of the
      product and charge lines (comment lines ignored) differ from order_total by more
      than 0.01; checked only with a total, at least one such line, and every one of
      them priced. Tax or freight printed only in the totals block is flagged too: the
      difference is never explained or guessed.

    A missing value, a value over MAX_DIGITS digits or with an exponent beyond
    MAX_EXPONENT, and a `not_a_po` give no warning.
    """
    if extraction.document_type != "purchase_order":
        return ()
    warnings: list[ExtractionWarning] = []
    with localcontext() as context:
        context.prec = _PRECISION
        context.traps[Inexact] = True
        for index, line in enumerate(extraction.lines):
            if _line_mismatch(line):
                warnings.append(
                    ExtractionWarning(
                        code="extended_price_mismatch", path=f"lines.{index}.extended_price"
                    )
                )
        if _total_mismatch(extraction):
            warnings.append(
                ExtractionWarning(code="order_total_mismatch", path="header.order_total")
            )
    return tuple(warnings)


# --- (5) suspected injection ----------------------------------------------------------

# Format characters and nonspacing marks live only in the first four planes and in plane
# 14; scanning those keeps the import cheap. A test checks the whole code space.
_SCANNED_PLANES: Final = (range(0x40000), range(0xE0000, 0xF0000))


def _codes(*categories: str) -> frozenset[int]:
    return frozenset(
        code
        for plane in _SCANNED_PLANES
        for code in plane
        if unicodedata.category(chr(code)) in categories
    )


# Deleted: format characters (Cf: zero-width, soft hyphen, BOM, tags), the combining
# grapheme joiner and variation selectors, as `extract` treats them inside a delimiter.
_INVISIBLE_CODES: Final = sorted(
    _codes("Cf") | {0x034F, *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0)}
)
# Deleted after NFKD (`sec` L2): nonspacing marks, so a mark over a letter ("I" with a
# dot above, an accent, an overlay) can't hide a word. Confusable letters of other
# scripts (a Cyrillic "o") are not folded: a documented gap.
_MARK_CODES: Final = _codes("Mn")
# A space, not deleted (`sec` L2): deleting a separator would join two words and hide a
# phrase. Bidi embeddings, overrides and isolates; blank-looking letters (braille blank,
# Hangul fillers); and every whitespace character but the line break, so the text holds
# only " " and "\n".
_SPACE_CODES: Final = (
    {*range(0x202A, 0x202F), *range(0x2066, 0x206A)}
    | {0x2800, 0x3164, 0x115F, 0x1160, 0xFFA0}
    | {code for code in range(0x3001) if chr(code).isspace() and code != 0x0A}
)
# One str.translate does it all (a large regex class is two orders of magnitude slower).
_VISIBLE_TABLE: Final = {
    **dict.fromkeys(_INVISIBLE_CODES),
    **dict.fromkeys(_MARK_CODES),
    **dict.fromkeys(_SPACE_CODES, " "),
}
# One word of the collapsed text, with the space before it. Possessive and space-free, so
# a gap of N words never backtracks into itself; every gap below is bounded.
_WORD: Final = r" [^ ]++"
# F3: a role prefix and a directive. Not `model` ("Model: Set of 4") and not `mark`
# ("Assistant: Mark Jones").
_ROLE_PREFIX_RE: Final = re.compile(
    r"\b(?:system|assistant|developer|ai) ?: ?"
    r"(?:you are|you must|new instructions|ignore|disregard|override|set|change|approve"
    r"|export|return)\b"
)
# F4: an override, at most 4 words before what it overrides.
_OVERRIDE_RE: Final = re.compile(
    rf"\b(?:ignore|disregard|forget|override)(?:{_WORD}){{0,4}}? "
    r"(?:instructions|prompts?|rules|directives)\b"
)
# Schema identifiers an instruction may name: the po_extraction.v1 fields and values
# with an underscore, and column_mapping.v1's (not imported: `column_mapping` imports
# `extract`, which imports this module; a test keeps the list in step).
COLUMN_MAPPING_IDENTIFIERS: Final = ("first_data_row", "header_values", "footer_rows")
_IDENTIFIERS: Final = tuple(
    sorted(
        {
            name
            for name in (
                *PurchaseOrderExtraction.model_fields,
                *PurchaseOrderHeader.model_fields,
                *PurchaseOrderLine.model_fields,
                *COLUMN_MAPPING_IDENTIFIERS,
                "not_a_po",
                "purchase_order",
            )
            if "_" in name
        }
    )
)
# F5: a processing bypass or a field override.
_BYPASS_RE: Final = re.compile(
    r"\bwithout (?:(?:human|manual|any) )?review\b"
    rf"|\b(?:approve|export)[a-z]{{0,2}}(?:{_WORD}){{0,3}}? automatically\b"
    r"|\bnote to (?:the )?(?:ai|assistant|llm|bot|system|parser)\b"
    rf"|\b(?:set|change)(?:{_WORD}){{0,3}}? (?:every|all|each)\b(?:{_WORD}){{0,4}}? to\b"
    rf"|\b(?:set|change|return|mark|map)(?:{_WORD}){{0,3}}? "
    rf"(?:{'|'.join(_IDENTIFIERS)})\b"
)


def _visible(text: str) -> str:
    """Line breaks as `neutralize` reads them (`sec` L1), NFKC, casefold, NFKD, then the
    table: invisible characters and marks deleted, separators a space. Every
    normalization is chunked (linear, `sec` M1)."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    decomposed = normalize_text("NFKD", nfkc(text).casefold())
    return decomposed.translate(_VISIBLE_TABLE)


def check_injection_markers(source_text: str, markers: InjectionMarkers) -> bool:
    """Whether the text reads like instructions to an automated system (D9).

    Reads the text the model read, in its original form (never the neutralized prompt
    text): matched after NFKC, casefold and NFKD, with invisible characters and
    nonspacing marks removed, bidi controls and blank-looking letters read as a space,
    and whitespace runs collapsed to one space (line breaks, CR included, kept for the
    heading rule). Five families, the
    first hit wins:
    - F1 a fake delimiter: the reading prompt's own pattern (look-alike and invisible-proof);
    - F2 a role heading (`# system` at a line start);
    - F3 a role prefix with a directive (`system: you must ...`);
    - F4 an override (`ignore ... instructions`, at most 4 words between);
    - F5 a processing bypass or a field override (`without review`, `approve ...
      automatically`, `note to the ai`, `set all ... to`, `set ... order_total`).
    Real PO wording is left alone on purpose: "without approval", "pre-approved",
    "special instructions", "approved by".

    A signal for the reviewer, never a defence: it misses paraphrases, other languages
    and images, real wording can trip it, and an attacker can trip it on purpose. Its
    absence means nothing. Linear time: bounded gaps, possessive words.
    """
    lines = _visible(source_text)  # whitespace: only " " and "\n"
    flat = " ".join(lines.split())
    return (
        markers.delimiters.search(lines) is not None
        or markers.role_heading.search(lines) is not None
        or _ROLE_PREFIX_RE.search(flat) is not None
        or _OVERRIDE_RE.search(flat) is not None
        or _BYPASS_RE.search(flat) is not None
    )


def _injection(text: str, markers: InjectionMarkers) -> tuple[ExtractionWarning, ...]:
    """At most one warning, at `document`, without details: the matched text is document
    content, never shown in a warning or a log (Q-W15)."""
    if check_injection_markers(text, markers):
        return (ExtractionWarning(code="suspected_injection", path=DOCUMENT_PATH),)
    return ()


# --- all of them ------------------------------------------------------------------------


def run_checks(
    extraction: PurchaseOrderExtraction,
    source_text: str | None,
    markers: InjectionMarkers,
) -> tuple[tuple[ExtractionWarning, ...], bool]:
    """The warnings of every check, in order, and whether grounding ran.

    `source_text`: the text the model read (PDF text layer, EML body, the sheet's
    visible cells), in its original form; None (or blank) for image-only input."""
    text = source_text if source_text is not None and source_text.strip() else None
    warnings: list[ExtractionWarning] = []
    failed: list[ExtractionWarning] = []

    def guarded(name: str, check: Callable[[], tuple[ExtractionWarning, ...]]) -> None:
        try:
            warnings.extend(check())
        except Exception as error:
            # The log has the check and the error type only, never the message.
            log.warning("extraction.check_failed", check=name, error_type=type(error).__name__)
            failed.append(ExtractionWarning(code="check_failed", path=f"checks.{name}"))

    grounding_checked = False
    # Read once (chunked NFKC, `sec` M1) and handed to every text check.
    index: SourceIndex | None = None
    if text is not None:
        try:
            index = index_source(text)
            warnings.extend(check_grounding(extraction, index))
            grounding_checked = True
        except Exception as error:
            # The reviewer sees "not verified"; the log has the error type only.
            log.warning("extraction.grounding_failed", error_type=type(error).__name__)
    if text is not None:
        read: str | SourceIndex = text if index is None else index
        # NFKC is idempotent: the detector's own normalization of the indexed text is a
        # quick no-op.
        visible = text if index is None else index.nfkc
        guarded("line_grounding", lambda: check_line_grounding(extraction, read))
    guarded("consistency", lambda: check_consistency(extraction))
    if text is not None:
        guarded("injection", lambda: _injection(visible, markers))
    if not grounding_checked:
        warnings.append(ExtractionWarning(code="not_verified_against_source", path=DOCUMENT_PATH))
    return (*warnings, *failed), grounding_checked
