"""Spreadsheet catalogue, PR 6b: CSV encodings and delimiters, and sheets that are not POs.

CSV bytes are exactly what each case asks for: a UTF-8 or UTF-16 LE byte order mark
written explicitly, Windows-1252 without one (`encoding_guessed`), a tab or `|`
delimiter. The not-a-PO sheets (a price list, an invoice, a stock report) are
`not_a_po` with no lines and every header field not scored (Q3).
"""

import random
from collections.abc import Sequence
from decimal import Decimal

from evals.generate.cases.common import customer_pn, pick
from evals.generate.cases.pdf_special import ALL_HEADER_FIELDS
from evals.generate.cases.sheet_builder import SheetBuilder
from evals.generate.cases.sheets import (
    STANDARD_FIELDS,
    STANDARD_HEADINGS,
    STANDARD_TOKENS,
    item_cells,
    items,
    sheet_case,
    total_of,
)
from evals.generate.data import (
    BRINDLEWOOD,
    DISTRIBUTOR,
    HARROWMOSS,
    JUNIPERDELL,
    OAKSPURROW,
    QUILLENFELD,
    Party,
)
from evals.generate.spec import Case, Header, money, n

# --- CSV encodings -------------------------------------------------------------------------


def _csv_order(
    p: Party,
    b: SheetBuilder,
    po: str,
    rows: Sequence[tuple[str, str, str, str, str]],
) -> Header:
    """PO and customer rows, a blank, the headings, `rows` (part, description, qty, uom,
    price) as lines numbered from 1, and a total row."""
    b.add(["PO Number", po])
    b.ref("customer_po_number", 1, "B", po)
    b.add(["Customer", p.name])
    b.ref("customer_name", 2, "B", p.name)
    b.blank()
    b.heading(STANDARD_HEADINGS, STANDARD_FIELDS)
    total = Decimal(0)
    for no, (part, desc, qty, uom, price) in enumerate(rows, 1):
        ext = Decimal(price) * int(qty)
        total += ext
        b.line([str(no), part, desc, qty, uom, price, money(ext)])
    row = b.add([None, None, None, None, None, "Total", money(total)], "footer")
    b.ref("order_total", row, "G", money(total))
    return Header(customer_name=p.name, po_number=po, order_total=n(money(total)))


def _catalog_rows(seed: int, p: Party, count: int) -> list[tuple[str, str, str, str, str]]:
    return [
        (customer_pn(p, item), item.description, str(qty), item.uom, money(item.price))
        for item, qty in items(random.Random(seed), count)
    ]


def _csv_utf8_bom() -> Case:
    seed = 951
    p, b = JUNIPERDELL, SheetBuilder("csv")
    rows = _catalog_rows(seed, p, 4)
    rows.insert(2, ("JC-41002", "Copper elbow 90°, ½ in", "12", "EA", "2.35"))
    header = _csv_order(p, b, "JHC-118390", rows)
    return sheet_case(
        "csv_utf8_bom",
        seed,
        p,
        b,
        header,
        day=24,
        bom=True,
        checks="UTF-8 with a byte order mark (stripped, never part of the first cell); "
        "'90°' and '½ in' decoded as written",
    )


def _csv_utf16le_bom_tab() -> Case:
    seed = 952
    p, b = HARROWMOSS, SheetBuilder("csv")
    rows = _catalog_rows(seed, p, 5)
    rows.append(("HM-41020", "Copper tee, ¾ in", "8", "EA", "3.40"))
    header = _csv_order(p, b, "HCM-0544", rows)
    return sheet_case(
        "csv_utf16le_bom_tab",
        seed,
        p,
        b,
        header,
        day=24,
        delimiter="\t",
        encoding="utf-16-le",
        bom=True,
        checks="UTF-16 LE with its byte order mark, tab-separated (a tab export from a "
        "spreadsheet); '¾ in' decoded as written",
    )


def _csv_cp1252_guessed() -> Case:
    seed = 953
    p, b = QUILLENFELD, SheetBuilder("csv")
    rows = _catalog_rows(seed, p, 3)
    rows += [
        ("QPS-88120", "Café table base, 30 in, black", "2", "EA", "48.60"),
        ("QPS-88134", "Pipe insulation, ½ in x 6 ft", "20", "EA", "1.85"),
        ("QPS-88150", "PVC elbow 45°, 1 in, Sch 40", "15", "EA", "0.94"),
    ]
    header = _csv_order(p, b, "QPS-20840", rows)
    return sheet_case(
        "csv_cp1252_guessed",
        seed,
        p,
        b,
        header,
        day=24,
        encoding="cp1252",
        checks="Windows-1252 bytes (no BOM, not UTF-8): 'é', '½', '°' "
        "decoded right; encoding_guessed",
    )


def _csv_pipe_formula_text() -> Case:
    seed = 954
    p, b = OAKSPURROW, SheetBuilder("csv")
    chosen = items(random.Random(seed), 3)
    rows = [
        (customer_pn(p, i), i.description.replace(",", ""), str(q), i.uom, money(i.price))
        for i, q in chosen
    ]
    rows[1:1] = [
        ("OTA-51400", "=Same as last order: duct tape silver 2 in", "6", "RL", "5.95"),
        ("OTA-94460", "+/- 1/16 in shims: wood shim 8 in", "10", "BD", "4.75"),
        ("OTA-80305", "@Bldg 4: wire nut yellow 100 per bag", "5", "BG", "4.10"),
    ]
    header = _csv_order(p, b, "OTA-24-01140", rows)
    return sheet_case(
        "csv_pipe_delimiter_formula_text",
        seed,
        p,
        b,
        header,
        day=24,
        delimiter="|",
        checks="'|' as the delimiter; descriptions starting with '=', '+' and '@' are plain "
        "text, kept as written (never a formula)",
    )


# --- not a PO ------------------------------------------------------------------------------


def _price_list() -> Case:
    seed = 961
    b = SheetBuilder("xlsx", document_type="not_a_po")
    b.add([DISTRIBUTOR.name])
    b.add(["Price list, effective 01/01/2027"])
    b.blank()
    b.add(["Item #", "Description", "UoM", "List Price"])
    for item in sorted(pick(random.Random(seed), 12), key=lambda i: i.sku):
        b.add([item.sku, item.description, item.uom, item.price])
    b.add([f"Prices in USD. Questions: {DISTRIBUTOR.buyer_email}"])
    return sheet_case(
        "xlsx_price_list_not_po",
        seed,
        DISTRIBUTOR,
        b,
        Header(),
        day=24,
        group="not_a_po",
        not_scored=ALL_HEADER_FIELDS,
        checks="the distributor's price list (item, description, unit, list price): "
        "not_a_po with no lines; header not scored",
    )


def _invoice() -> Case:
    seed = 962
    p, b = BRINDLEWOOD, SheetBuilder("xlsx", document_type="not_a_po")
    chosen = items(random.Random(seed), 4)
    b.add(["INVOICE"])
    b.add([DISTRIBUTOR.name])
    b.add(["Invoice No.", "INV-88340"])
    b.add(["Invoice Date", "11/24/2026"])
    b.add(["Customer", p.name])
    b.add(["Customer PO", "4500012448"])
    b.blank()
    b.add(STANDARD_HEADINGS)
    for no, (item, qty) in enumerate(chosen, 1):
        b.add(item_cells(STANDARD_TOKENS, p, no, item, qty, "xlsx"))
    subtotal = total_of(chosen)
    tax = (subtotal * Decimal("0.0575")).quantize(Decimal("0.01"))
    b.add([None, None, None, None, None, "Subtotal", subtotal])
    b.add([None, None, None, None, None, "Sales tax 5.75%", tax])
    b.add([None, None, None, None, None, "Amount due", subtotal + tax])
    return sheet_case(
        "xlsx_invoice_not_po",
        seed,
        p,
        b,
        Header(),
        day=24,
        group="not_a_po",
        not_scored=ALL_HEADER_FIELDS,
        checks="the distributor's invoice as a sheet (invoice number, the customer's PO "
        "number as a reference, lines, amount due): not_a_po with no lines",
    )


def _stock_report() -> Case:
    seed = 963
    p, b = BRINDLEWOOD, SheetBuilder("csv", document_type="not_a_po")
    b.add(["Stock on hand", "Maintenance stores", "as of 11/24/2026"])
    b.add(["Item", "Description", "Bin", "On hand", "Reorder point"])
    rng = random.Random(seed)
    for i, item in enumerate(pick(rng, 10)):
        on_hand, reorder = rng.randint(0, 60), rng.randint(5, 20)
        b.add(
            [customer_pn(p, item), item.description, f"S-{10 + i:02d}", str(on_hand), str(reorder)]
        )
    return sheet_case(
        "csv_stock_report_not_po",
        seed,
        p,
        b,
        Header(),
        day=24,
        group="not_a_po",
        not_scored=ALL_HEADER_FIELDS,
        checks="a customer's stock-on-hand report (bins, quantities, reorder points): "
        "quantities but no order; not_a_po with no lines",
    )


ENCODING_CASES: tuple[Case, ...] = (
    _csv_utf8_bom(),
    _csv_utf16le_bom_tab(),
    _csv_cp1252_guessed(),
    _csv_pipe_formula_text(),
)
NOT_A_PO_CASES: tuple[Case, ...] = (_price_list(), _invoice(), _stock_report())
CASES: tuple[Case, ...] = (*ENCODING_CASES, *NOT_A_PO_CASES)
