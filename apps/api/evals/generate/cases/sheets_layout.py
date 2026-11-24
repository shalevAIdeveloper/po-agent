"""Spreadsheet catalogue, PR 6b: header shapes, values, footers and negatives.

Built like `sheets.py` (`SheetBuilder` + `sheet_case`); the README's catalogue table
lists what each case checks. Truths PR 5 can't produce by design are `not_scored`, each
with its reason and follow-up.
"""

import random
from datetime import date
from decimal import Decimal
from typing import Final

from evals.generate.cases.common import customer_pn, d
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
from evals.generate.data import (
    BRINDLEWOOD,
    CORVANTHE,
    FENWHISTLE,
    HARROWMOSS,
    JUNIPERDELL,
    KESTRELWICK,
    OAKSPURROW,
    QUILLENFELD,
    SILVERQUILL,
    TALLOWFEN,
)
from evals.generate.spec import Case, DateText, Header, Num, money, n, n_as

# Follow-up M1-SHEET-COMMENT (PR 6b): PR 5 makes a line of a note row, but can't tell it
# is a comment when it sits in a mapped column, nor keep its text when it doesn't.
COMMENT_IN_MAPPED_COLUMN: Final = (
    "sheet path: a note row in a mapped column is a product line in PR 5, the truth is a "
    "comment (Follow-up M1-SHEET-COMMENT)"
)
COMMENT_IN_UNMAPPED_COLUMN: Final = (
    "sheet path: a note row in an unmapped column is a comment line with no description "
    "in PR 5, the truth keeps the note as its description (Follow-up M1-SHEET-COMMENT)"
)
QTY_WITH_UNIT: Final = (
    "sheet path: '12 CS' in a qty cell is unparsed_value (null qty, no uom) by design "
    "(Q-PR5-2); the truth is qty 12, uom CS"
)
DATE_CELL_RAW: Final = "sheet path: a real date cell is read as ISO, not in its displayed form"

# --- header shapes -------------------------------------------------------------------------


def _total_footer(b: SheetBuilder, total: Decimal, label_column: int, width: int) -> Num:
    """A "Total" footer row: the label in `label_column` (0-based), the amount after it;
    referenced as the order total."""
    cells: list[object] = [None] * width
    cells[label_column], cells[label_column + 1] = "Total", total
    row = b.add(cells, "footer")  # type: ignore[arg-type]
    column = chr(ord("A") + label_column + 1)
    b.ref("order_total", row, column, b.text(row, column))
    return Num(b.text(row, column), total)


def _headings_row1() -> Case:
    seed = 921
    p, b = SILVERQUILL, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    total = _total_footer(b, total_of(chosen), 5, 7)
    return sheet_case(
        "xlsx_headings_row1",
        seed,
        p,
        b,
        Header(order_total=total),
        day=22,
        checks="column headings in row 1 and nothing above them: first_data_row 2, no "
        "header fact but the total",
    )


def _two_heading_rows() -> Case:
    seed = 922
    p, b = CORVANTHE, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.add(["Purchase Order 4500012406"])
    b.ref("customer_po_number", 1, "A", "4500012406")
    b.add([None, "Item", None, "Quantity", None, "Pricing", None])
    b.merges += ["B2:C2", "D2:E2", "F2:G2"]
    b.heading(
        ("Line", "Our Item #", "Description", "Qty", "UoM", "Unit", "Extended"),
        STANDARD_FIELDS,
    )
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    total = _total_footer(b, total_of(chosen), 5, 7)
    return sheet_case(
        "xlsx_two_heading_rows",
        seed,
        p,
        b,
        Header(po_number="4500012406", order_total=total),
        day=22,
        checks="two heading rows: a group label row (Item / Quantity / Pricing) above the "
        "field labels; the field labels are the heading, the group row is in rows_skipped",
    )


def _csv_no_heading_row() -> Case:
    seed = 923
    p, b = JUNIPERDELL, SheetBuilder("csv")
    chosen = items(random.Random(seed), 7)
    b.map_columns(STANDARD_FIELDS)
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "csv"))
    return sheet_case(
        "csv_no_heading_row",
        seed,
        p,
        b,
        Header(),
        day=22,
        checks="a CSV of order lines with no heading row and no header: first_data_row 1, "
        "every header field null",
    )


def _unlabeled_item_column() -> Case:
    seed = 924
    p, b = QUILLENFELD, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.add(["PO QPS-20771"])
    b.ref("customer_po_number", 1, "A", "QPS-20771")
    b.heading(
        (None, "Description", "Qty", "UoM", "Price", "Amount"),
        (
            "customer_part_number",
            "description",
            "qty",
            "uom",
            "unit_price",
            "extended_price",
        ),
    )
    tokens: tuple[Token, ...] = ("cpn", "desc", "qty", "uom", "price", "ext")
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(tokens, p, no, item, qty, "xlsx"))
    total = _total_footer(b, total_of(chosen), 4, 6)
    return sheet_case(
        "xlsx_unlabeled_item_column",
        seed,
        p,
        b,
        Header(po_number="QPS-20771", order_total=total),
        day=22,
        checks="the one item-number column has no heading: it is the customer's part number",
    )


def _po_label_in_one_cell() -> Case:
    seed = 925
    p, b = FENWHISTLE, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 5)
    b.add([p.name])
    b.ref("customer_name", 1, "A", p.name)
    b.add(["PO#: 4500012411"])
    b.ref("customer_po_number", 2, "A", "4500012411")
    b.add(["Date", "11/19/2026"])
    b.ref("po_date", 3, "B", "11/19/2026")
    b.blank()
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    total = _total_footer(b, total_of(chosen), 5, 7)
    header = Header(
        customer_name=p.name,
        po_number="4500012411",
        po_date=d("11/19/2026", 2026, 11, 19),
        order_total=total,
    )
    return sheet_case(
        "xlsx_po_label_in_one_cell",
        seed,
        p,
        b,
        header,
        day=22,
        checks="'PO#: 4500012411' with label and value in one cell (the number alone is "
        "the PO), the date as label and value in two cells (the label row is in "
        "rows_skipped)",
    )


def _header_facts_right_of_table() -> Case:
    seed = 926
    p, b = OAKSPURROW, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    facts = [
        ("PO Number", "OTA-24-01102"),
        ("Order Date", "11/22/2026"),
        ("Deliver By", "12/01/2026"),
        ("Buyer", p.buyer),
    ]
    b.heading((*STANDARD_HEADINGS, None, *facts[0]), (*STANDARD_FIELDS, None, None, None))
    for no, (item, qty) in enumerate(chosen, 1):
        extra: tuple[str | None, ...] = (None, *facts[no]) if no < len(facts) else ()
        b.line([*item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"), *extra])
    b.ref("customer_po_number", 1, "J", "OTA-24-01102")
    b.ref("po_date", 2, "J", "11/22/2026")
    b.ref("requested_ship_date", 3, "J", "12/01/2026")
    total = _total_footer(b, total_of(chosen), 5, 7)
    header = Header(
        po_number="OTA-24-01102",
        po_date=d("11/22/2026", 2026, 11, 22),
        ship_date=d("12/01/2026", 2026, 12, 1),
        order_total=total,
    )
    return sheet_case(
        "xlsx_header_facts_right_of_table",
        seed,
        p,
        b,
        header,
        day=22,
        widths=(("I", 14.0), ("J", 16.0)),
        checks="the order facts (PO number, dates, buyer) in two columns to the right of "
        "the table, on the table's own rows: read as header facts; the line raw_text "
        "keeps the cells printed on its row",
    )


# --- negatives -----------------------------------------------------------------------------


def _credit_negative_amounts() -> Case:
    seed = 927
    p, b = KESTRELWICK, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 4)
    b.add(["PO KMW-56012"])
    b.ref("customer_po_number", 1, "A", "KMW-56012")
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    returned = chosen[0][0]
    credit = "Credit: returned, damaged in transit"
    b.line([5, customer_pn(p, returned), credit, 1, "EA", "(5.00)", "(5.00)"])
    b.line([6, None, "Allowance: late delivery on PO KMW-55960", 1, "EA", "5.00-", "5.00-"])
    total = _total_footer(b, total_of(chosen) - Decimal("10.00"), 5, 7)
    return sheet_case(
        "xlsx_credit_negative_amounts",
        seed,
        p,
        b,
        Header(po_number="KMW-56012", order_total=total),
        day=23,
        checks="a credit line printed (5.00) and an allowance printed 5.00- as text cells: "
        "-5.00 each, with negative_value",
    )


# --- values --------------------------------------------------------------------------------


def _zero_padded_parts() -> Case:
    seed = 931
    p, b = TALLOWFEN, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    parts: list[str | int] = ["00123", "04410", "00087", 512, "01200", "00009"]
    b.add(["Purchase order THG-31877"])
    b.ref("customer_po_number", 1, "A", "THG-31877")
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    for no, ((item, qty), part) in enumerate(zip(chosen, parts, strict=True), 1):
        cells = item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx")
        cells[1] = part
        if isinstance(part, int):
            # A number cell shown as 00512 by its format (Excel's "00000").
            b.formats.append((f"B{len(b.rows) + 1}", "00000"))
        b.line(cells)
    total = _total_footer(b, total_of(chosen), 5, 7)
    return sheet_case(
        "xlsx_zero_padded_parts",
        seed,
        p,
        b,
        Header(po_number="THG-31877", order_total=total),
        day=23,
        checks="zero-padded part numbers: text cells '00123', '00087', and a number cell "
        "formatted 00000 shown as '00512': every one kept with its zeros",
    )


def _date_cell_and_text_date() -> Case:
    seed = 932
    p, b = HARROWMOSS, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 5)
    b.add(["PO", "HCM-0512"])
    b.ref("customer_po_number", 1, "B", "HCM-0512")
    b.add(["PO Date", date(2026, 11, 23)])
    b.formats.append(("B2", "m/d/yyyy"))
    b.ref("po_date", 2, "B", "2026-11-23")
    b.add(["Ship Date", "12/03/26"])
    b.ref("requested_ship_date", 3, "B", "12/03/26")
    b.blank()
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    total = _total_footer(b, total_of(chosen), 5, 7)
    header = Header(
        po_number="HCM-0512",
        po_date=DateText("11/23/2026", date(2026, 11, 23)),
        ship_date=d("12/03/26", 2026, 12, 3),
        order_total=total,
    )
    return sheet_case(
        "xlsx_date_cell_and_text_date",
        seed,
        p,
        b,
        header,
        day=23,
        not_scored=(("header.po_date_raw", DATE_CELL_RAW),),
        checks="a PO date in a real date cell (read as ISO) and a ship date typed as text "
        "'12/03/26' (US month/day: 2026-12-03, raw text kept)",
    )


def _csv_money_formats() -> Case:
    p, b = CORVANTHE, SheetBuilder("csv")
    b.add(["PO Number", "CBM-PO-30644"])
    b.ref("customer_po_number", 1, "B", "CBM-PO-30644")
    b.blank()
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    rows = [
        ("CBM-97010", "Pallet rack upright frame, 12 ft", "1", "EA", "$1,234.50", "$1,234.50"),
        ("CBM-97022", "Hose bibb key, four-way", "3", "EA", "$12", "$36.00"),
        ("CBM-60019", "Paper towel, roll, 800 ft", "4", "CS", "$42.00", "$168.00"),
        ("CBM-51400", "Duct tape, silver, 2 in x 60 yd", "6", "RL", "$5.95", "$35.70"),
    ]
    for no, row in enumerate(rows, 1):
        b.line([str(no), *row])
    total = sum((n(row[5]).value or Decimal(0) for row in rows), Decimal(0))
    printed = f"${money(total)}"
    footer = b.add([None, None, None, None, None, "Total", printed], "footer")
    b.ref("order_total", footer, "G", printed)
    return sheet_case(
        "csv_money_formats",
        933,
        p,
        b,
        Header(po_number="CBM-PO-30644", order_total=n(printed)),
        day=23,
        checks="money with a dollar sign and a thousands separator ('$1,234.50'), and a "
        "whole-dollar '$12' (no decimals): read as 1234.50 and 12",
    )


def _refused_value_forms() -> Case:
    seed = 934
    p, b = BRINDLEWOOD, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 3)
    b.add(["PO 4500012427"])
    b.ref("customer_po_number", 1, "A", "4500012427")
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    b.line(item_cells(STANDARD_TOKENS, p, 1, *chosen[0], "xlsx"))
    liners = "Trash liners, 40-45 gal, 1.5 mil"
    b.line([2, "BFC-60012", liners, "12 CS", None, Decimal("38.50"), Decimal("462.00")])
    b.patch_line(1, qty=n_as("12 CS", "12"), uom="CS")
    b.line([3, "BFC-31012", "LED wall pack, 40W, 5000K", 2, "EA", "1.234,50", "2.469,00"])
    b.line([4, "BFC-72160", "Safety glasses, gray lens (sample)", 2, "EA", "N/C", "N/C"])
    b.line(item_cells(STANDARD_TOKENS, p, 5, *chosen[1], "xlsx"))
    b.line(item_cells(STANDARD_TOKENS, p, 6, *chosen[2], "xlsx"))
    total = total_of([chosen[0], chosen[1], chosen[2]]) + Decimal("462.00") + Decimal("2469.00")
    footer_total = _total_footer(b, total, 5, 7)
    return sheet_case(
        "xlsx_refused_value_forms",
        seed,
        p,
        b,
        Header(po_number="4500012427", order_total=footer_total),
        day=23,
        not_scored=(("lines.1.qty", QTY_WITH_UNIT), ("lines.1.uom", QTY_WITH_UNIT)),
        checks="value forms PR 5 refuses, each unparsed_value with raw_text kept: '12 CS' "
        "in a qty cell (truth qty 12, uom CS, not scored), a European '1.234,50' (null: "
        "US notation only) and 'N/C' (null)",
    )


# --- footers -------------------------------------------------------------------------------


def _notes_row_after_table() -> Case:
    seed = 935
    p, b = KESTRELWICK, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 5)
    b.add(["PO KMW-56030"])
    b.ref("customer_po_number", 1, "A", "KMW-56030")
    b.heading((*STANDARD_HEADINGS, "Comments"), (*STANDARD_FIELDS, None))
    comments = {2: "Rush", 4: "Same as last order"}
    for no, (item, qty) in enumerate(chosen, 1):
        b.line([*item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"), comments.get(no)])
    total = _total_footer(b, total_of(chosen), 5, 8)
    b.blank()
    note = f"All items to dock 4; call {p.phone} on arrival"
    _, index = b.note([None] * 7 + [note])
    return sheet_case(
        "xlsx_notes_row_after_table",
        seed,
        p,
        b,
        Header(po_number="KMW-56030", order_total=total),
        day=23,
        not_scored=((f"lines.{index}.description", COMMENT_IN_UNMAPPED_COLUMN),),
        widths=(("H", 40.0),),
        checks="a notes row below the total, written in the unmapped Comments column: a "
        "comment line (no mapped column holds a value); its text is the description in "
        "the truth, which PR 5 can't give (M1-SHEET-COMMENT)",
    )


def _note_in_mapped_column() -> Case:
    seed = 936
    p, b = QUILLENFELD, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.add(["PO QPS-20802"])
    b.ref("customer_po_number", 1, "A", "QPS-20802")
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    for no, (item, qty) in enumerate(chosen[:3], 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    _, index = b.note([None, None, "Items below: Building 4, second floor"])
    for no, (item, qty) in enumerate(chosen[3:], 4):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    total = _total_footer(b, total_of(chosen), 5, 7)
    return sheet_case(
        "xlsx_note_in_mapped_column",
        seed,
        p,
        b,
        Header(po_number="QPS-20802", order_total=total),
        day=23,
        not_scored=((f"lines.{index}.line_type", COMMENT_IN_MAPPED_COLUMN),),
        checks="a section note typed in the Description column between lines: a comment "
        "line in the truth, a product line in PR 5 (M1-SHEET-COMMENT, line_type not "
        "scored); its description is scored",
    )


def _total_row_with_part_number() -> Case:
    seed = 937
    p, b = SILVERQUILL, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.add(["PO SGA-1102"])
    b.ref("customer_po_number", 1, "A", "SGA-1102")
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    total = total_of(chosen)
    quantity = sum(qty for _, qty in chosen)
    row = b.add([None, "TOTAL", "Order total", quantity, None, None, total], "footer")
    b.ref("order_total", row, "G", b.text(row, "G"))
    return sheet_case(
        "xlsx_total_row_with_part_number",
        seed,
        p,
        b,
        Header(po_number="SGA-1102", order_total=Num(b.text(row, "G"), total)),
        day=24,
        checks="a total row shaped like an item ('TOTAL' in the part-number column, the "
        "total quantity in the Qty column): a footer, not a line, listed in rows_skipped",
    )


def _no_numeric_columns() -> Case:
    seed = 938
    p, b = OAKSPURROW, SheetBuilder("xlsx")
    chosen = items(random.Random(seed), 6)
    b.add(["PO 4500012433"])
    b.ref("customer_po_number", 1, "A", "4500012433")
    b.add(["Quantities and prices per blanket agreement BA-3108"])
    b.heading(("Part #", "Description", "Unit"), ("customer_part_number", "description", "uom"))
    for no, (item, qty) in enumerate(chosen, 1):
        b.line(item_cells(("cpn", "desc", "uom"), p, no, item, qty, "xlsx"))
    return sheet_case(
        "xlsx_no_numeric_columns",
        seed,
        p,
        b,
        Header(po_number="4500012433"),
        day=24,
        checks="a release listing parts, descriptions and units only: no numeric column is "
        "mapped, so qty and prices are null; the heading is still found",
    )


VALUE_CASES: tuple[Case, ...] = (
    _zero_padded_parts(),
    _date_cell_and_text_date(),
    _csv_money_formats(),
    _refused_value_forms(),
)
FOOTER_CASES: tuple[Case, ...] = (
    _notes_row_after_table(),
    _note_in_mapped_column(),
    _total_row_with_part_number(),
    _no_numeric_columns(),
)
HEADER_SHAPE_CASES: tuple[Case, ...] = (
    _headings_row1(),
    _two_heading_rows(),
    _csv_no_heading_row(),
    _unlabeled_item_column(),
    _po_label_in_one_cell(),
    _header_facts_right_of_table(),
)
NEGATIVE_CASES: tuple[Case, ...] = (_credit_negative_amounts(),)
CASES: tuple[Case, ...] = (*HEADER_SHAPE_CASES, *VALUE_CASES, *FOOTER_CASES, *NEGATIVE_CASES)
