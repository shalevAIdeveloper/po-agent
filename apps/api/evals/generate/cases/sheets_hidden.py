"""Spreadsheet catalogue, PR 6b: hidden cells and workbooks (XLSX only).

The truth is the visible document: hidden rows and columns (`hidden="1"`, an autofilter,
`width="0"`, `zeroHeight`) are never lines or values, and the parser's
`hidden_cells_ignored` carries their counts. Other sheets are never read. The hidden
cases print no order total: a total that counted a hidden line would not add up to the
visible lines, and the truth would have to pick one.
"""

import random
from collections.abc import Sequence
from datetime import date
from decimal import Decimal

from evals.generate.cases.sheet_builder import SheetBuilder
from evals.generate.cases.sheets import (
    STANDARD_FIELDS,
    STANDARD_HEADINGS,
    STANDARD_TOKENS,
    Token,
    item_cells,
    items,
    sheet_case,
    total_of,
)
from evals.generate.cases.sheets_layout import total_footer
from evals.generate.data import (
    BRINDLEWOOD,
    CORVANTHE,
    FENWHISTLE,
    HARROWMOSS,
    JUNIPERDELL,
    KESTRELWICK,
    TALLOWFEN,
    Item,
    Party,
)
from evals.generate.spec import AutoFilter, Case, ExtraSheet, Header

# --- hidden cells --------------------------------------------------------------------------


def _po_and_heading(
    b: SheetBuilder,
    po: str,
    headings: Sequence[str | None] = STANDARD_HEADINGS,
    fields: Sequence[str | None] = STANDARD_FIELDS,
) -> None:
    b.add([f"PO {po}"])
    b.ref("customer_po_number", 1, "A", po)
    b.heading(headings, fields)


def _hidden_row_line() -> Case:
    seed = 941
    p, b = JUNIPERDELL, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 7)
    _po_and_heading(b, "JHC-118355")
    for no, (item, qty) in enumerate(chosen, 1):
        cells = item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx")
        if no == 4:
            b.hidden(cells)  # a cancelled line, hidden rather than deleted
        else:
            b.line(cells)
    return sheet_case(
        "xlsx_hidden_row_line",
        seed,
        p,
        b,
        Header(po_number="JHC-118355"),
        day=24,
        checks='line 4 sits in a hidden row (hidden="1"): not a line, not in raw_text; '
        "hidden_cells_ignored with 1 hidden row",
    )


def _hidden_price_column() -> Case:
    seed = 942
    p, b = TALLOWFEN, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.hide_columns("F", "G")
    _po_and_heading(
        b,
        "THG-31902",
        STANDARD_HEADINGS,
        ("line_no", "customer_part_number", "description", "qty", "uom", None, None),
    )
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    return sheet_case(
        "xlsx_hidden_price_column",
        seed,
        p,
        b,
        Header(po_number="THG-31902"),
        day=24,
        checks='the Unit Price and Ext Price columns are hidden (hidden="1"): the visible '
        "order has no prices, so every price is null; hidden_cells_ignored with 2 columns",
    )


def _autofilter_hidden_rows() -> Case:
    seed = 943
    p, b = CORVANTHE, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 9)
    _po_and_heading(b, "CBM-PO-30671")
    kept = "EA"
    for no, (item, qty) in enumerate(chosen, 1):
        cells = item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx")
        if item.uom == kept:
            b.line(cells)
        else:
            b.hidden(cells)
    if not 2 <= len(b.lines) <= 7:
        raise ValueError("pick a seed that filters out some lines and keeps some")
    last = len(b.rows)
    return sheet_case(
        "xlsx_autofilter_hidden_rows",
        seed,
        p,
        b,
        Header(po_number="CBM-PO-30671"),
        day=24,
        autofilter=AutoFilter(f"A2:G{last}", 4, (kept,)),
        checks="an autofilter on UoM shows only the EA lines; the filtered-out rows carry "
        'hidden="1": not lines; hidden_cells_ignored with their count',
    )


def _zero_width_column() -> Case:
    seed = 944
    p, b = HARROWMOSS, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.hide_columns("D", zero_width=True)
    _po_and_heading(
        b,
        "HCM-0530",
        ("Line", "Our Item #", "Description", "Our Cost", "Qty", "UoM", "Unit Price", "Ext Price"),
        (
            "line_no",
            "customer_part_number",
            "description",
            None,
            "qty",
            "uom",
            "unit_price",
            "extended_price",
        ),
    )
    tokens: tuple[Token, ...] = (
        "no",
        "cpn",
        "desc",
        lambda _no, item: (item.price * Decimal("0.62")).quantize(Decimal("0.01")),
        "qty",
        "uom",
        "price",
        "ext",
    )
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(tokens, p, no, item, qty, "xlsx"))
    total = total_footer(b, total_of(chosen), 6, 8)
    return sheet_case(
        "xlsx_zero_width_column",
        seed,
        p,
        b,
        Header(po_number="HCM-0530", order_total=total),
        day=24,
        checks='an internal cost column squeezed to width="0" (no hidden attribute): never '
        "read, absent from raw_text; hidden_cells_ignored with 1 column",
    )


def _zero_height_default_rows() -> Case:
    seed = 945
    p, b = FENWHISTLE, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 8)
    _po_and_heading(b, "FRB-7901")
    for no, (item, qty) in enumerate(chosen, 1):
        cells = item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx")
        if no in (3, 6):
            b.hidden(cells)
        else:
            b.line(cells)
    return sheet_case(
        "xlsx_zero_height_default_rows",
        seed,
        p,
        b,
        Header(po_number="FRB-7901"),
        day=24,
        zero_height=True,
        checks='<sheetFormatPr zeroHeight="1">: rows without a custom height are hidden '
        "(no hidden attribute on them); lines 3 and 6 are such rows: not lines; "
        "hidden_cells_ignored with 2 rows",
    )


# --- workbooks -----------------------------------------------------------------------------


def _simple_order(
    seed: int, p: Party, po: str, count: int
) -> tuple[SheetBuilder, list[tuple[Item, int]], Header]:
    b = SheetBuilder("xlsx")
    chosen = items(random.Random(seed), count)
    _po_and_heading(b, po)
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    total = total_footer(b, total_of(chosen), 5, 7)
    return b, chosen, Header(po_number=po, order_total=total)


def _second_visible_sheet() -> Case:
    seed = 946
    p = BRINDLEWOOD
    b, _, header = _simple_order(seed, p, "4500012448", 5)
    b.sheets.append(
        ExtraSheet(
            "Delivery schedule",
            (
                ("Week of", "Dock", "Contact"),
                (date(2026, 11, 30), "Receiving Dock B", p.buyer),
                (date(2026, 12, 7), "Receiving Dock B", p.buyer),
            ),
        )
    )
    return sheet_case(
        "xlsx_second_visible_sheet",
        seed,
        p,
        b,
        header,
        day=24,
        checks="the order on sheet 1 and a delivery schedule on a second visible sheet: "
        "only the first visible sheet is read; other_sheets_ignored names the second",
    )


def _hidden_first_sheet() -> Case:
    seed = 947
    p = KESTRELWICK
    b, chosen, header = _simple_order(seed, p, "KMW-56071", 6)
    lookup = tuple((item.sku, item.description, item.price) for item, _ in chosen)
    b.sheets.append(
        ExtraSheet("Lookup", (("SKU", "Description", "Price"), *lookup), "hidden", first=True)
    )
    return sheet_case(
        "xlsx_hidden_first_sheet",
        seed,
        p,
        b,
        header,
        day=24,
        checks="a hidden first sheet (a lookup table) and the order on sheet 2: the first "
        "visible sheet is read; hidden_sheets_ignored",
    )


def _macro_enabled_workbook() -> Case:
    seed = 948
    p = TALLOWFEN
    b, _, header = _simple_order(seed, p, "THG-31920", 5)
    return sheet_case(
        "xlsx_macro_enabled_workbook",
        seed,
        p,
        b,
        header,
        day=24,
        macros=True,
        checks="a macro-enabled workbook (an inert xl/vbaProject.bin and the .xlsm content "
        "type, saved as source.xlsx): read as XLSX, the macro part never run; "
        "macros_ignored",
    )


def _formula_cached_and_uncached() -> Case:
    seed = 949
    p, b = CORVANTHE, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    _po_and_heading(b, "CBM-PO-30688")
    uncached = 4
    for no, (item, qty) in enumerate(chosen, 1):
        cells = item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx")
        row = len(b.rows) + 1
        if no == uncached:
            cells[6] = None  # saved without a cached value: nothing is shown
        b.formulas.append((f"G{row}", f"D{row}*F{row}"))
        b.line(cells)
    first, last = 3, len(b.rows)
    total = total_footer(b, total_of(chosen), 5, 7)
    b.formulas.append((f"G{len(b.rows)}", f"SUM(G{first}:G{last})"))
    return sheet_case(
        "xlsx_formula_cached_and_uncached",
        seed,
        p,
        b,
        Header(po_number="CBM-PO-30688", order_total=total),
        day=24,
        checks="Ext Price and the total are formulas with cached values (read as numbers); "
        "line 4's formula has no cached value: its extended price is null; "
        "formula_without_value with a count of 1",
    )


HIDDEN_CASES: tuple[Case, ...] = (
    _hidden_row_line(),
    _hidden_price_column(),
    _autofilter_hidden_rows(),
    _zero_width_column(),
    _zero_height_default_rows(),
)
WORKBOOK_CASES: tuple[Case, ...] = (
    _second_visible_sheet(),
    _hidden_first_sheet(),
    _macro_enabled_workbook(),
    _formula_cached_and_uncached(),
)
CASES: tuple[Case, ...] = (*HIDDEN_CASES, *WORKBOOK_CASES)
