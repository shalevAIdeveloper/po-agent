"""Spreadsheet catalogue, PR 6b: header shapes, values, footers and negatives.

Built like `sheets.py` (`SheetBuilder` + `sheet_case`); the README's catalogue table
lists what each case checks. Truths PR 5 can't produce by design are `not_scored`, each
with its reason and follow-up.
"""

import random
from decimal import Decimal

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
    CORVANTHE,
    FENWHISTLE,
    JUNIPERDELL,
    KESTRELWICK,
    OAKSPURROW,
    QUILLENFELD,
    SILVERQUILL,
)
from evals.generate.spec import Case, Header, Num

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


HEADER_SHAPE_CASES: tuple[Case, ...] = (
    _headings_row1(),
    _two_heading_rows(),
    _csv_no_heading_row(),
    _unlabeled_item_column(),
    _po_label_in_one_cell(),
    _header_facts_right_of_table(),
)
NEGATIVE_CASES: tuple[Case, ...] = (_credit_negative_amounts(),)
CASES: tuple[Case, ...] = (*HEADER_SHAPE_CASES, *NEGATIVE_CASES)
