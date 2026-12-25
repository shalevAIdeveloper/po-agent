"""Builds a sheet case's grid, its truth lines and its oracle mapping in one pass.

Each row is added with a role:
- `title`: above the table and not order data (listed in `rows_skipped` unless every
  non-empty cell is referenced by a header or address reference);
- `heading`: the column headings directly above the first data row (never listed);
- `line`: an order line (truth line and pipeline line);
- `gap`: a row the PR 5 pipeline turns into a line but that is not one (a mid-table
  subtotal or repeated heading outside the mapping sample: Follow-up M1-SHEET-TAIL);
- `footer`: totals, tax, signature (in the oracle's `footer_rows`, always listed);
- `note`: a free-text row inside or after the table: a `comment` line in the truth,
  whose `description` is the note (PR 5 builds a line from it too: a `product` line
  when the note sits in a mapped column, a comment with no description otherwise; the
  case lists the difference as not_scored, Follow-up M1-SHEET-COMMENT);
- `hidden`: a hidden row (`SheetDoc.hidden_rows`): never read, so never a line and
  never in `rows_skipped`.

Hidden and zero-width columns (`hide_columns`) are never read either: their cells are
left out of the truth, `raw_text` and the `rows_skipped` texts, and the other columns
keep their letters (as PR 5 does).

The expected extraction warnings are derived from the roles and the cells: the
`rows_skipped` rule (owner, M4) and the cell normalization of `app.extraction.values`
(Q-PR5-2), which is what decides `unparsed_value` / `negative_value` for a sheet. The
parser's warnings (`input_warnings`) and the table warnings with their details
(`table_warnings`) are derived from the finished `SheetDoc`.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Final, Literal

from app.extraction.column_mapping import whole_token_in
from app.extraction.inputs.errors import InputWarningCode
from app.extraction.inputs.limits import MAX_SHEET_NAMES
from app.extraction.inputs.table import clean_sheet_name
from app.extraction.values import to_decimal, to_line_no
from evals.generate.render_sheet import letter, render_csv, shown
from evals.generate.spec import (
    CellValue,
    ExtraSheet,
    Line,
    Num,
    Oracle,
    OracleRef,
    SheetDoc,
    WarningSpec,
)

Role = Literal["title", "heading", "line", "gap", "footer", "note", "hidden"]
Cells = Sequence[CellValue | None]
SEPARATOR: Final = " | "
_ATTR: Final = {
    "line_no": "no",
    "customer_part_number": "cpn",
    "vendor_part_number": "vpn",
    "description": "desc",
    "qty": "qty",
    "uom": "uom",
    "unit_price": "price",
    "extended_price": "ext",
}
_NUMERIC: Final = ("qty", "unit_price", "extended_price")
ADDRESS_PARTS: Final = (
    "name",
    "attention",
    "line1",
    "line2",
    "city",
    "state",
    "postal_code",
    "country",
)


@dataclass
class SheetBuilder:
    kind: Literal["xlsx", "csv"]
    rows: list[tuple[CellValue | None, ...]] = field(default_factory=list)
    roles: list[Role | None] = field(default_factory=list)
    columns: tuple[tuple[str, str], ...] = ()  # (letter, field): the oracle's mapping
    refs: list[OracleRef] = field(default_factory=list)
    addresses: list[tuple[str, tuple[tuple[int, str], ...]]] = field(default_factory=list)
    lines: list[Line] = field(default_factory=list)
    merges: list[str] = field(default_factory=list)
    formats: list[tuple[str, str]] = field(default_factory=list)
    hidden_columns: list[str] = field(default_factory=list)  # `<col hidden="1">`
    zero_width: list[str] = field(default_factory=list)  # `<col width="0">`
    sheets: list[ExtraSheet] = field(default_factory=list)
    formulas: list[tuple[str, str]] = field(default_factory=list)  # (ref, formula)
    document_type: Literal["purchase_order", "not_a_po"] = "purchase_order"

    # --- rows ----------------------------------------------------------------------------

    def add(self, cells: Sequence[CellValue | None], role: Role = "title") -> int:
        self.rows.append(tuple(cells))
        self.roles.append(role)
        return len(self.rows)

    def blank(self) -> None:
        self.rows.append(())
        self.roles.append(None)

    def hidden(self, cells: Cells) -> int:
        """A hidden row: in the file, never read."""
        return self.add(cells, "hidden")

    def hide_columns(self, *letters: str, zero_width: bool = False) -> None:
        """Columns the parser drops: `hidden="1"`, or `width="0"` with `zero_width`."""
        (self.zero_width if zero_width else self.hidden_columns).extend(letters)

    def _hidden_indices(self) -> set[int]:
        return {_index(c) for c in (*self.hidden_columns, *self.zero_width)}

    def visible(self, cells: Cells) -> tuple[CellValue | None, ...]:
        """The row as the parser reads it: hidden columns' cells are None."""
        hidden = self._hidden_indices()
        return tuple(None if i in hidden else c for i, c in enumerate(cells))

    def text(self, row: int, column: str) -> str:
        if self.roles[row - 1] == "hidden" or _index(column) in self._hidden_indices():
            raise ValueError(f"{column}{row} is hidden: nothing can reference it")
        cells = self.rows[row - 1]
        index = _index(column)
        value = cells[index] if index < len(cells) else None
        if value is None:
            raise ValueError(f"no cell at {column}{row}")
        return self._shown(row, index, value)

    def _shown(self, row: int, index: int, value: CellValue) -> str:
        """The cell's text as the parser reads it (its number format included)."""
        return shown(value, self.kind, dict(self.formats).get(f"{letter(index + 1)}{row}"))

    def map_columns(self, fields: Sequence[str | None]) -> None:
        """The column mapping of a table with no heading row: `fields[i]` for column i."""
        self.columns = tuple(
            (letter(i + 1), name) for i, name in enumerate(fields) if name is not None
        )

    def patch_line(self, index: int, **changes: object) -> None:
        """The truth of line `index` where it differs from the cells (e.g. `12 CS` in the
        qty cell is qty 12 and uom CS): the case lists the paths as not_scored."""
        self.lines[index] = replace(self.lines[index], **changes)  # type: ignore[arg-type]

    def heading(self, cells: Sequence[str | None], fields: Sequence[str | None]) -> int:
        """The headings row; `fields[i]` is the line field column i holds (None: unmapped)."""
        self.map_columns(fields)
        return self.add(cells, "heading")

    def line(self, cells: Sequence[CellValue | None], *, kind: str = "product") -> int:
        """An order line: its truth is read from the mapped cells (values, not text)."""
        number = self.add(cells, "line")
        values: dict[str, object] = {}
        hidden = self._hidden_indices()
        for column, name in self.columns:
            index = _index(column)
            if index in hidden:
                raise ValueError(f"column {column} is hidden: the mapping can't name it")
            value = cells[index] if index < len(cells) else None
            if value is None:
                continue
            text = self._shown(number, index, value)
            attr = _ATTR[name]
            if name in _NUMERIC:
                parsed = Decimal(value) if isinstance(value, int | Decimal) else to_decimal(text)
                values[attr] = Num(text, parsed)
            elif name == "line_no":
                values[attr] = text
            else:
                values[attr] = text.strip()
        raw = self._row_text(number, cells)
        self.lines.append(Line(kind=kind, raw=raw, **values))  # type: ignore[arg-type]
        return number

    def note(self, cells: Cells) -> tuple[int, int]:
        """A note row: a comment line whose description is the row's one visible cell.
        Returns (row number, line index)."""
        number = self.add(cells, "note")
        seen = self.visible(cells)
        texts = [self._shown(number, i, c).strip() for i, c in enumerate(seen) if c is not None]
        if len(texts) != 1:
            raise ValueError("a note row holds exactly one visible cell")
        raw = self._row_text(number, cells)
        self.lines.append(Line(kind="comment", desc=texts[0], raw=raw))
        return number, len(self.lines) - 1

    # --- references ----------------------------------------------------------------------

    def ref(self, name: str, row: int, column: str, value: str) -> None:
        cell = self.text(row, column)
        if not whole_token_in(cell, value, signed=name == "order_total"):
            raise ValueError(f"{value!r} is not whole tokens of {column}{row}")
        self.refs.append(OracleRef(name, row, column, value))

    def address(self, name: str, cells: Sequence[tuple[int, str]]) -> tuple[str, ...]:
        """The address cells in reading order; returns their texts (the address lines)."""
        texts = tuple(self.text(row, column) for row, column in cells)
        self.addresses.append((name, tuple(cells)))
        return texts

    # --- the result ----------------------------------------------------------------------

    def _non_empty(self) -> list[tuple[int, tuple[CellValue | None, ...], Role]]:
        """The rows the parser reads (hidden rows and columns left out), as it reads them."""
        found = []
        for i, (cells, role) in enumerate(zip(self.rows, self.roles, strict=True)):
            seen = self.visible(cells)
            if role not in (None, "hidden") and any(c is not None for c in seen):
                found.append((i + 1, seen, role))
        return found

    def _row_text(self, row: int, cells: Cells) -> str:
        return SEPARATOR.join(
            self._shown(row, i, c) for i, c in enumerate(self.visible(cells)) if c is not None
        )

    def gap_texts(self) -> tuple[str, ...]:
        """The raw_text PR 5 gives each gap row's (wrong) line."""
        return tuple(self._row_text(n, c) for n, c, role in self._non_empty() if role == "gap")

    def first_data_row(self) -> int | None:
        return next((n for n, _, role in self._non_empty() if role == "line"), None)

    def footer_rows(self) -> tuple[int, ...]:
        return tuple(n for n, _, role in self._non_empty() if role == "footer")

    def oracle(self) -> Oracle:
        if self.document_type == "not_a_po":
            if self.lines or self.refs or self.addresses or self.footer_rows():
                raise ValueError("not_a_po: no lines, header references or footers")
            return Oracle(first_data_row=None, columns=(), document_type="not_a_po")
        return Oracle(
            first_data_row=self.first_data_row(),
            columns=self.columns,
            header_values=tuple(self.refs),
            addresses=tuple(self.addresses),
            footer_rows=self.footer_rows(),
        )

    def warnings(self) -> tuple[WarningSpec, ...]:
        """rows_skipped (every non-empty row that is no line and isn't the heading or fully
        referenced), then each pipeline line's cell warnings, in the pipeline's order."""
        rows = self._non_empty()
        first = self.first_data_row()
        if first is None:
            return ()
        used = {(r.row, r.column) for r in self.refs}
        used |= {cell for _, cells in self.addresses for cell in cells}
        above = [(n, cells, role) for n, cells, role in rows if n < first]
        skipped: list[tuple[int, str]] = []
        for i, (number, cells, role) in enumerate(above):
            heading = role == "heading" and i == len(above) - 1
            fully_used = all(
                c is None or (number, letter(j + 1)) in used for j, c in enumerate(cells)
            )
            if not heading and not fully_used:
                skipped.append((number, self._row_text(number, cells)))
        skipped += [(n, self._row_text(n, c)) for n, c, role in rows if role == "footer"]
        found: list[WarningSpec] = []
        if skipped:
            found.append(
                WarningSpec(
                    "rows_skipped",
                    "lines",
                    rows=tuple(n for n, _ in skipped),
                    texts=tuple(t for _, t in skipped),
                    has_details=True,
                )
            )
        for header_ref in self.refs:
            if header_ref.field == "order_total":
                total = to_decimal(header_ref.value)
                if total is None:
                    found.append(WarningSpec("unparsed_value", "header.order_total"))
                elif total < 0:
                    found.append(WarningSpec("negative_value", "header.order_total"))
        index = 0
        for number, cells, role in rows:
            if role not in ("line", "gap", "note"):
                continue
            for column, name in self.columns:
                position = _index(column)
                value = cells[position] if position < len(cells) else None
                if value is None:
                    continue
                text = self._shown(number, position, value).strip()
                path = f"lines.{index}.{name}"
                if name == "line_no" and to_line_no(text) is None:
                    found.append(WarningSpec("unparsed_value", path))
                elif name in _NUMERIC:
                    amount = to_decimal(text)
                    if amount is None:
                        found.append(WarningSpec("unparsed_value", path))
                    elif amount < 0:
                        found.append(WarningSpec("negative_value", path))
            index += 1
        return tuple(found)

    def document(self, **options: object) -> SheetDoc:
        width = max((len(r) for r in self.rows), default=0)
        rows = tuple(tuple(r) + (None,) * (width - len(r)) for r in self.rows)
        return SheetDoc(
            kind=self.kind,
            rows=rows,
            oracle=self.oracle(),
            merges=tuple(self.merges),
            formats=tuple(self.formats),
            gap_rows=tuple(n for n, _, role in self._non_empty() if role == "gap"),
            hidden_rows=tuple(i + 1 for i, role in enumerate(self.roles) if role == "hidden"),
            hidden_columns=tuple(self.hidden_columns),
            zero_width=tuple(self.zero_width),
            sheets=tuple(self.sheets),
            formulas=tuple(self.formulas),
            **options,  # type: ignore[arg-type]
        )


# --- the parser's warnings, from the finished document ------------------------------------


def _has_data(rows: Sequence[Cells]) -> bool:
    return any(c is not None for row in rows for c in row)


def _hidden_counts(doc: SheetDoc) -> tuple[int, int]:
    """Hidden rows holding data (in any column) and hidden columns holding data (in any
    row), as `xlsx_scan` counts them."""
    hidden = {_index(c) for c in (*doc.hidden_columns, *doc.zero_width)}
    rows = sum(1 for n in doc.hidden_rows if any(c is not None for c in doc.rows[n - 1]))
    columns = sum(1 for i in hidden if any(i < len(r) and r[i] is not None for r in doc.rows))
    return rows, columns


def _uncached_formulas(doc: SheetDoc) -> int:
    hidden = {_index(c) for c in (*doc.hidden_columns, *doc.zero_width)}
    count = 0
    for ref, _ in doc.formulas:
        letters = ref.rstrip("0123456789")
        row, index = int(ref[len(letters) :]), _index(letters)
        cells = doc.rows[row - 1]
        cached = cells[index] if index < len(cells) else None
        if cached is None and row not in doc.hidden_rows and index not in hidden:
            count += 1
    return count


def _other_sheets(doc: SheetDoc) -> tuple[tuple[str, ...], int, bool]:
    """(names the parser keeps, visible sheets with data not read, a hidden one with data)."""
    for sheet in doc.sheets:
        if sheet.first and sheet.state == "visible" and _has_data(sheet.rows):
            raise ValueError(f"{sheet.title!r}: a visible sheet with data first is the one read")
    names: list[str] = []
    others = 0
    for sheet in (s for s in doc.sheets if not s.first):
        if sheet.state == "visible" and _has_data(sheet.rows):
            others += 1
            name = clean_sheet_name(sheet.title)
            if name is not None and len(names) < MAX_SHEET_NAMES:
                names.append(name)
    hidden = any(s.state == "hidden" and _has_data(s.rows) for s in doc.sheets)
    return tuple(names), others, hidden


def input_warnings(doc: SheetDoc) -> tuple[InputWarningCode, ...]:
    """The parser's warnings, in its order (`xlsx.py` / `csvfile.py`)."""
    if doc.kind == "csv":
        try:
            render_csv(doc).decode("utf-8")
        except UnicodeDecodeError:
            return () if doc.bom else ("encoding_guessed",)
        return ()
    found: list[InputWarningCode] = []
    _, others, hidden_sheets = _other_sheets(doc)
    if others:
        found.append("other_sheets_ignored")
    if hidden_sheets:
        found.append("hidden_sheets_ignored")
    if any(_hidden_counts(doc)):
        found.append("hidden_cells_ignored")
    if _uncached_formulas(doc):
        found.append("formula_without_value")
    if doc.macros:
        found.append("macros_ignored")
    return tuple(found)


def table_warnings(doc: SheetDoc) -> tuple[WarningSpec, ...]:
    """`spreadsheet.table_warnings`: other sheets' names, hidden counts, uncached formulas."""
    if doc.kind == "csv":
        return ()
    found: list[WarningSpec] = []
    names, others, _ = _other_sheets(doc)
    if others:
        found.append(WarningSpec("other_sheets_ignored", "table", names=names, has_details=True))
    rows, columns = _hidden_counts(doc)
    if rows or columns:
        found.append(
            WarningSpec(
                "hidden_cells_ignored",
                "table",
                hidden_rows=rows,
                hidden_columns=columns,
                has_details=True,
            )
        )
    uncached = _uncached_formulas(doc)
    if uncached:
        found.append(
            WarningSpec("formula_without_value", "table", count=uncached, has_details=True)
        )
    return tuple(found)


def _index(column: str) -> int:
    number = 0
    for char in column:
        number = number * 26 + ord(char) - ord("A") + 1
    return number - 1


ADDRESS_PARTS_REASON: Final = (
    "sheet path: an address is raw_text only (Q-PR5-3), its parts are never produced"
)


def address_not_scored(name: str) -> tuple[tuple[str, str], ...]:
    """A sheet address is raw_text only in PR 5 (Q-PR5-3): its parts can't be produced."""
    return tuple((f"header.{name}.{part}", ADDRESS_PARTS_REASON) for part in ADDRESS_PARTS)
