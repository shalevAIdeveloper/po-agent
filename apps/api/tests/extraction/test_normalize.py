"""Chunked Unicode normalization (`sec` M1 of the extraction-checks review).

CPython's `unicodedata.normalize` is quadratic on long runs of expanding characters
(U+FDFA is 18 characters in NFKC): 200k of them took ~23 s in one call. `grounding.nfkc`
normalizes in chunks cut before a character nothing can compose with or reorder past,
so the result is identical and the time linear."""

import random
import time
import unicodedata

import pytest

from app.extraction.grounding import nfkc, normalize_text
from app.extraction.schema import PurchaseOrderExtraction
from tests.extraction.test_schema import a_document, a_line

# Characters that compose, reorder or expand: combining marks of several classes, Hangul
# jamo (algorithmic composition), precomposed and compatibility characters, U+FDFA,
# fullwidth forms, ligatures, a non-starter decomposition (U+0344), newlines, ASCII.
_ALPHABET = "aeiouAEIOU \n\r\t0123456789<>/#ְཱི̧̖̀́̈̈́ٓͅ각가ㄱéÅÅẛΐİﷺﬁＡ１①㎡اآ"


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("form", ["NFKC", "NFKD"])
def test_chunked_normalization_equals_the_whole_string(seed: int, form: str) -> None:
    rng = random.Random(seed)  # noqa: S311 - test data, not security
    # Long lines without a break too, so the cut inside a line is exercised.
    length = rng.choice((10, 5_000, 20_000))
    text = "".join(rng.choice(_ALPHABET) for _ in range(length))
    assert normalize_text(form, text) == unicodedata.normalize(form, text)  # type: ignore[arg-type]


def test_a_run_of_marks_after_a_cut_point_is_kept_whole() -> None:
    text = "a" * 4095 + "e" + "̖́" * 3000 + "b"
    assert nfkc(text) == unicodedata.normalize("NFKC", text)


def test_nfkc_is_fast_on_expanding_characters() -> None:
    start = time.perf_counter()
    nfkc("ﷺ" * 200_000)
    assert time.perf_counter() - start < 5


def test_run_checks_on_200k_expanding_characters_is_fast() -> None:
    # The PDF / EML text cap (MAX_TEXT_CHARS) of U+FDFA, every check included.
    from app.extraction.checks import run_checks
    from app.extraction.extract import PO_MARKERS

    extraction = PurchaseOrderExtraction.model_validate(a_document(lines=[a_line()] * 50))
    start = time.perf_counter()
    run_checks(extraction, "ﷺ" * 200_000, PO_MARKERS)
    # About 4 s on an idle dev machine (was ~33 s before chunking): headroom for CI load.
    assert time.perf_counter() - start < 10


def test_run_checks_on_a_1m_character_table_is_fast() -> None:
    # MAX_TABLE_CHARS of sheet text, mixed with expanding characters, every check.
    from app.extraction.checks import run_checks
    from app.extraction.spreadsheet import TABLE_MARKERS

    row = "00123-A | Widget ﷺ blue | 12 | $1,234.50 | ignore | set | <<\n"
    text = (row * (1_000_000 // len(row) + 1))[:1_000_000]
    extraction = PurchaseOrderExtraction.model_validate(a_document(lines=[a_line()] * 200))
    start = time.perf_counter()
    run_checks(extraction, text, TABLE_MARKERS)
    assert time.perf_counter() - start < 15


def test_str_split_splits_on_exactly_what_backslash_s_matches() -> None:
    # `fold` removes whitespace with str.split() instead of re `\s+` (faster).
    import re

    pattern = re.compile(r"\s")
    for code in range(0x110000):
        char = chr(code)
        assert (pattern.match(char) is not None) == char.isspace(), hex(code)
