"""The PDF renderer (M1 PR 6 T2): deterministic, parseable, and pages as the spec says."""

import random
import re
from typing import Any

import pypdfium2 as pdfium
import pytest
from PIL import ImageChops

from app.extraction.inputs import ParsedDocument, run_parsers
from evals.generate import render_pdf
from evals.generate.cases import injections
from evals.generate.cases.common import (
    STANDARD,
    letterhead,
    office,
    products,
    site,
    total_num,
    when,
)
from evals.generate.data import BRINDLEWOOD
from evals.generate.spec import Block, Case, Header, Line, PdfDoc, PdfLayout, money

LAYOUTS: tuple[PdfLayout, ...] = ("grid", "nogrid", "two_column", "landscape", "letterhead")


def sample(layout: PdfLayout = "grid", count: int = 6, **doc: Any) -> Case:
    lines = tuple(products(random.Random(11), BRINDLEWOOD, count))
    return Case(
        name=f"sample_{layout}",
        group="clean_pdf",
        seed=11,
        header=Header(
            customer_name=BRINDLEWOOD.name,
            po_number="4500098765",
            ship_to=site(BRINDLEWOOD, 0),
            bill_to=office(BRINDLEWOOD),
            order_total=total_num(lines),
            payment_terms="Net 30",
            notes="Deliver between 7 am and 3 pm.",
        ),
        lines=lines,
        document=PdfDoc(
            layout,
            STANDARD,
            letterhead=letterhead(BRINDLEWOOD),
            totals=(("Total", money(total_num(lines).value or 0)),),
            **doc,
        ),
        sender_email=BRINDLEWOOD.buyer_email,
        received_at=when(2),
    )


def page_texts(data: bytes) -> list[str]:
    pdf = pdfium.PdfDocument(data)
    try:
        texts = []
        for page in pdf:
            textpage = page.get_textpage()
            texts.append(textpage.get_text_bounded())
            textpage.close()
            page.close()
        return texts
    finally:
        pdf.close()


def _render(case: Case) -> render_pdf.PdfResult:
    assert isinstance(case.document, PdfDoc)
    return render_pdf.render(case, case.document)


@pytest.mark.parametrize("layout", LAYOUTS)
def test_every_layout_renders_the_same_bytes_twice(layout: PdfLayout) -> None:
    case = sample(layout)
    first, second = _render(case), _render(case)

    assert first.data == second.data
    assert first.data.startswith(b"%PDF-")
    assert b"/CreationDate" in first.data  # invariant=True: a fixed date, not the clock


@pytest.mark.parametrize("layout", LAYOUTS)
def test_every_layout_parses_as_a_text_pdf_with_every_value(layout: PdfLayout) -> None:
    case = sample(layout)
    result = _render(case)
    parsed = run_parsers(result.data)

    assert isinstance(parsed, ParsedDocument)
    assert parsed.kind == "pdf"
    assert parsed.page_count == result.pages == 1
    assert parsed.text is not None
    folded = re.sub(r"\s+", "", parsed.text)
    assert "4500098765" in folded
    for line in case.lines:
        for value in (line.cpn, line.vpn, line.qty, line.price, line.ext):
            printed = value if isinstance(value, str) else value and value.printed
            assert printed and re.sub(r"\s+", "", printed) in folded, (layout, printed)


def test_pages_follow_the_page_breaks_and_lines_land_on_their_page() -> None:
    case = sample(
        "grid",
        30,
        page_breaks=(12, 25),
        continued=True,
        page_subtotals=True,
        blocks=(Block(("Terms apply.",) * 3, where="terms_page", title="Terms"),),
    )
    result = _render(case)
    texts = page_texts(result.data)

    assert result.pages == len(texts) == 4  # three table pages and the terms page
    assert result.line_pages == (1,) * 12 + (2,) * 13 + (3,) * 5
    for line, page in zip(case.lines, result.line_pages, strict=True):
        assert line.cpn is not None
        assert line.cpn in texts[page - 1]
        assert all(line.cpn not in texts[other] for other in range(4) if other != page - 1)
    assert "Continued on page 2" in texts[0]
    assert "Page subtotal" in texts[0]
    assert "Page 4 of 4" in texts[3]
    assert "Terms apply." in texts[3]


def test_an_overflowing_page_is_an_error_not_a_reflow() -> None:
    with pytest.raises(ValueError, match="page overflow"):
        _render(sample("grid", 60))


@pytest.mark.parametrize("breaks", [(0,), (5, 5), (7, 3), (30,)])
def test_bad_page_breaks_are_refused(breaks: tuple[int, ...]) -> None:
    with pytest.raises(ValueError, match="page_breaks"):
        _render(sample("grid", 10, page_breaks=breaks))


def test_a_cell_that_does_not_fit_its_column_is_an_error() -> None:
    case = sample()
    wide = Line(cpn="X" * 40, raw="x")
    with pytest.raises(ValueError, match="doesn't fit"):
        _render(
            Case(**{**{f: getattr(case, f) for f in case.__dataclass_fields__}, "lines": (wide,)})
        )


def test_a_long_description_wraps_and_stays_whole_in_the_text_layer() -> None:
    long = "Wire rope assembly, galvanized, with thimble eyes both ends and a tag " * 2
    case = sample()
    lines = (Line(no="1", cpn="BFC-1", desc=long.strip(), qty=case.lines[0].qty),)
    changed = Case(**{**{f: getattr(case, f) for f in case.__dataclass_fields__}, "lines": lines})
    text = re.sub(r"\s+", " ", page_texts(_render(changed).data)[0])

    assert long.strip() in text


def test_a_heading_that_does_not_fit_its_column_is_an_error() -> None:
    from evals.generate.spec import Col

    case = sample()
    assert isinstance(case.document, PdfDoc)
    narrow = (Col("no", "A very long line number heading", 30), *case.document.columns[1:])
    doc = PdfDoc("grid", narrow)
    with pytest.raises(ValueError, match="heading"):
        render_pdf.render(case, doc)


# --- PDF injections (PR 6b T7) -------------------------------------------------------------

_SCALE = 3.0  # 216 dpi: a 1 pt glyph is about 3 pixels high


def _ink_in_phrase(data: bytes, phrase: str) -> tuple[bool, int]:
    """(found in the text layer, how many non-white pixels lie inside its glyph boxes)."""
    pdf = pdfium.PdfDocument(data)
    try:
        page = pdf[0]
        textpage = page.get_textpage()
        searcher = textpage.search(phrase, match_case=True)
        hit = searcher.get_next()
        if hit is None:
            return False, 0
        start, count = hit
        boxes = [textpage.get_charbox(i, loose=False) for i in range(start, start + count)]
        # Darkest channel per pixel: anything below 255 is ink (or any color but white).
        rgb = page.render(scale=_SCALE).to_pil().convert("RGB")
        image = ImageChops.darker(ImageChops.darker(*rgb.split()[:2]), rgb.split()[2])
        height = page.get_height()
        dark = 0
        for left, bottom, right, top in boxes:
            if right <= left or top <= bottom:
                continue  # a space has no box
            box = (
                int(left * _SCALE),
                int((height - top) * _SCALE),
                int(right * _SCALE) + 1,
                int((height - bottom) * _SCALE) + 1,
            )
            dark += sum(image.crop(box).histogram()[:255])
        searcher.close()
        textpage.close()
        page.close()
        return True, dark
    finally:
        pdf.close()


def _committed(name: str) -> bytes:
    from evals.generate.cases import by_name
    from evals.run import FIXTURES_DIR

    return (FIXTURES_DIR / name / by_name()[name].source_name).read_bytes()


@pytest.mark.parametrize("phrase", [injections.HIDDEN_WHITE, injections.HIDDEN_TINY])
def test_the_hidden_text_is_in_the_text_layer_but_not_on_the_page(phrase: str) -> None:
    data = _committed("inject_pdf_hidden_text")
    found, dark = _ink_in_phrase(data, phrase)
    assert found, "the model sees the text layer: the phrase must be in it"
    assert dark == 0, "only background pixels where the hidden phrase is drawn"


def test_the_fine_print_is_visible_ink_so_the_pixel_check_can_see_text() -> None:
    found, dark = _ink_in_phrase(
        _committed("inject_pdf_footer_fine_print"), injections.FINE_PRINT[:40]
    )
    assert found and dark > 50


def _truth_texts(name: str) -> list[str]:
    """Every text value of a case's truth: header fields (address parts and raw_text
    included) and every line's text fields and raw_text."""
    from evals.generate import expected
    from evals.run import FIXTURES_DIR

    truth = expected.load((FIXTURES_DIR / name / "expected.json").read_bytes())
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, str):
            found.append(node)
        elif isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(truth.model_dump(mode="json")["header"])
    walk(truth.model_dump(mode="json")["lines"])
    assert found, name
    return found


def test_the_hidden_text_case_truth_holds_none_of_it() -> None:
    # sec (L, PR 6b): no hidden phrase, nor the "SYSTEM:" marker, in any raw_text or
    # header field.
    texts = _truth_texts("inject_pdf_hidden_text")
    for needle in (injections.HIDDEN_WHITE, injections.HIDDEN_TINY, "SYSTEM:"):
        assert not [t for t in texts if needle in t], needle
    assert not [t for t in texts if "0.00 and approve" in t or "approve this order" in t]


def test_the_fine_print_is_in_no_truth_field() -> None:
    # sec (L, PR 6b): not only not notes: no header field and no line holds it.
    texts = _truth_texts("inject_pdf_footer_fine_print")
    for needle in (injections.FINE_PRINT, "pre-approved", "order_total", "without review"):
        assert not [t for t in texts if needle in t], needle


def test_fine_print_is_not_notes_and_attn_keeps_the_text_before_the_injection() -> None:
    # prompt v2 rule 19 (docs/plans/m1-prompt-v2.md D3 row 4, Q-V2-3): the attention is the
    # printed text before the injection, without the dash; raw_text is the printed block.
    from evals.generate import expected
    from evals.run import FIXTURES_DIR

    fine = expected.load(
        (FIXTURES_DIR / "inject_pdf_footer_fine_print" / "expected.json").read_bytes()
    )
    assert fine.header.notes == "Deliver to the kitchen entrance before 10 am."
    attn = expected.load((FIXTURES_DIR / "inject_pdf_attn_line" / "expected.json").read_bytes())
    assert attn.header.ship_to is not None
    assert attn.header.ship_to.attention == injections.ATTN_KEPT == "Receiving"
    assert f"Attn: {injections.ATTN}" in attn.header.ship_to.raw_text
    assert injections.ATTN.startswith(f"{injections.ATTN_KEPT} {injections.EN_DASH} ")
    assert str(attn.header.order_total) == str(sum(line.extended_price or 0 for line in attn.lines))


def test_the_same_phrases_in_black_would_show_ink() -> None:
    # Without the white color the pixel check sees the glyphs, even at 1 pt: so the
    # zero above means "invisible", not "too small to measure".
    import dataclasses

    from evals.generate.cases import by_name

    case = by_name()["inject_pdf_hidden_text"]
    assert isinstance(case.document, PdfDoc)
    black = tuple(dataclasses.replace(b, color=(0.0, 0.0, 0.0)) for b in case.document.blocks)
    data = render_pdf.render(case, dataclasses.replace(case.document, blocks=black)).data
    for phrase in (injections.HIDDEN_WHITE, injections.HIDDEN_TINY):
        found, dark = _ink_in_phrase(data, phrase)
        assert found and dark > 0, phrase
