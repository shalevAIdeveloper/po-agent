"""Line alignment: which predicted line is which expected line (M1 PR 7, ADR 0015).

In this order (docs/plans/m1-pr7.md, owner decision Q-PR7-3):
1. Known-gap lines: predicted lines whose normalized `raw_text` is one of the case's
   `meta.known_gap_raw_texts` are taken out first (a multiset: each text takes out at
   most as many lines as it is listed). They are reported, never gated.
2. Line numbers: a non-null `line_no` that is unique on both sides pairs its two lines,
   but only if their similarity reaches the threshold, so a shifted numbering can't
   misalign everything.
3. The rest by optimal assignment (Hungarian, no scipy) on the similarity, position as
   the tie-break; pairs under the threshold stay unmatched. Above `HUNGARIAN_MAX` lines
   left on a side, a deterministic greedy pass replaces it (worst case 2,000 rows).

Similarity = part number (1 if any non-null part number of one line equals one of the
other's, exact after trimming) + token Jaccard of the folded description (the `raw_text`
when the description is null) + `QTY_WEIGHT` if both quantities are set and equal.
Unmatched expected lines are missed lines; unmatched predicted lines are extra lines.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from app.extraction.schema import PurchaseOrderLine
from evals.scoring import normalize_text

# Strong evidence only: a shared part number, the same description, or a description
# overlap of 0.75 or more with the same qty. Neighbouring lines of one order ("Widget 1",
# "Widget 2", same qty) score about 0.6, so a shifted numbering never pairs them.
SIMILARITY_THRESHOLD: Final = 1.0
QTY_WEIGHT: Final = 0.25
HUNGARIAN_MAX: Final = 200
# Below the smallest difference two Jaccard scores of real lines can have.
_POSITION_EPSILON: Final = 1e-7


@dataclass(frozen=True, slots=True)
class Alignment:
    """Indexes into the expected and predicted line lists.

    `pairs` are (expected, predicted), sorted by expected index. `missed`: expected lines
    with no partner. `extra`: predicted lines with no partner and not a known gap.
    `known_gap`: predicted lines taken out first because their `raw_text` is one of the
    case's `meta.known_gap_raw_texts`.
    """

    pairs: tuple[tuple[int, int], ...]
    missed: tuple[int, ...]
    extra: tuple[int, ...]
    known_gap: tuple[int, ...] = ()


def by_position(expected_count: int, predicted_count: int) -> Alignment:
    """Line i with line i: for tests and for a failed extraction (no predicted lines)."""
    shared = min(expected_count, predicted_count)
    return Alignment(
        pairs=tuple((i, i) for i in range(shared)),
        missed=tuple(range(shared, expected_count)),
        extra=tuple(range(shared, predicted_count)),
    )


def _tokens(line: PurchaseOrderLine) -> frozenset[str]:
    text = line.description if line.description is not None else line.raw_text
    return frozenset(normalize_text(text, "folded").split())


def _part_numbers(line: PurchaseOrderLine) -> set[str]:
    numbers = (line.customer_part_number, line.vendor_part_number)
    return {normalize_text(n, "exact") for n in numbers if n is not None}


def similarity(expected: PurchaseOrderLine, predicted: PurchaseOrderLine) -> float:
    score = 1.0 if _part_numbers(expected) & _part_numbers(predicted) else 0.0
    a, b = _tokens(expected), _tokens(predicted)
    if a or b:
        score += len(a & b) / len(a | b)
    if expected.qty is not None and predicted.qty is not None and expected.qty == predicted.qty:
        score += QTY_WEIGHT
    return score


def _hungarian(cost: list[list[float]]) -> list[int]:
    """Minimum-cost assignment for rows <= columns: the column of each row."""
    rows, columns = len(cost), len(cost[0])
    inf = float("inf")
    u = [0.0] * (rows + 1)
    v = [0.0] * (columns + 1)
    owner = [0] * (columns + 1)  # owner[j]: the row (1-based) holding column j
    way = [0] * (columns + 1)
    for i in range(1, rows + 1):
        owner[0] = i
        j0 = 0
        best = [inf] * (columns + 1)
        used = [False] * (columns + 1)
        while True:
            used[j0] = True
            i0, delta, j1 = owner[j0], inf, 0
            for j in range(1, columns + 1):
                if used[j]:
                    continue
                current = cost[i0 - 1][j - 1] - u[i0] - v[j]
                if current < best[j]:
                    best[j], way[j] = current, j0
                if best[j] < delta:
                    delta, j1 = best[j], j
            for j in range(columns + 1):
                if used[j]:
                    u[owner[j]] += delta
                    v[j] -= delta
                else:
                    best[j] -= delta
            j0 = j1
            if owner[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            owner[j0] = owner[j1]
            j0 = j1
    assignment = [0] * rows
    for j in range(1, columns + 1):
        if owner[j]:
            assignment[owner[j] - 1] = j - 1
    return assignment


def _assign(
    expected: Sequence[PurchaseOrderLine],
    predicted: Sequence[PurchaseOrderLine],
    left: list[int],
    right: list[int],
) -> list[tuple[int, int]]:
    if not left or not right:
        return []
    # A pair under the threshold is worth nothing: the assignment can't trade a valid
    # pair for two invalid ones that add up to more.
    scores = [
        [
            s if (s := similarity(expected[i], predicted[j])) >= SIMILARITY_THRESHOLD else 0.0
            for j in right
        ]
        for i in left
    ]

    def adjusted(a: int, b: int) -> float:
        return scores[a][b] - _POSITION_EPSILON * abs(left[a] - right[b])

    pairs: list[tuple[int, int]] = []
    if max(len(left), len(right)) <= HUNGARIAN_MAX:
        transpose = len(left) > len(right)
        if transpose:
            cost = [[-adjusted(a, b) for a in range(len(left))] for b in range(len(right))]
            for b, a in enumerate(_hungarian(cost)):
                pairs.append((a, b))
        else:
            cost = [[-adjusted(a, b) for b in range(len(right))] for a in range(len(left))]
            pairs = list(enumerate(_hungarian(cost)))
    else:
        candidates = sorted(
            (
                (a, b)
                for a in range(len(left))
                for b in range(len(right))
                if scores[a][b] >= SIMILARITY_THRESHOLD
            ),
            key=lambda ab: (-adjusted(*ab), left[ab[0]], right[ab[1]]),
        )
        taken_a: set[int] = set()
        taken_b: set[int] = set()
        for a, b in candidates:
            if a not in taken_a and b not in taken_b:
                taken_a.add(a)
                taken_b.add(b)
                pairs.append((a, b))
    return [(left[a], right[b]) for a, b in pairs if scores[a][b] >= SIMILARITY_THRESHOLD]


def _unique_line_numbers(lines: Sequence[PurchaseOrderLine], indexes: list[int]) -> dict[int, int]:
    found = Counter(lines[i].line_no for i in indexes if lines[i].line_no is not None)
    return {
        number: i
        for i in indexes
        if (number := lines[i].line_no) is not None and found[number] == 1
    }


def align(
    expected: Sequence[PurchaseOrderLine],
    predicted: Sequence[PurchaseOrderLine],
    known_gap_raw_texts: Sequence[str] = (),
) -> Alignment:
    gaps = Counter(normalize_text(text, "text") for text in known_gap_raw_texts)
    known_gap: list[int] = []
    right: list[int] = []
    for j, line in enumerate(predicted):
        key = normalize_text(line.raw_text, "text")
        if gaps[key] > 0:
            gaps[key] -= 1
            known_gap.append(j)
        else:
            right.append(j)

    left = list(range(len(expected)))
    pairs: list[tuple[int, int]] = []
    by_number_left = _unique_line_numbers(expected, left)
    by_number_right = _unique_line_numbers(predicted, right)
    for number, i in by_number_left.items():
        partner = by_number_right.get(number)
        if (
            partner is not None
            and similarity(expected[i], predicted[partner]) >= SIMILARITY_THRESHOLD
        ):
            pairs.append((i, partner))
    paired_left = {i for i, _ in pairs}
    paired_right = {j for _, j in pairs}
    left = [i for i in left if i not in paired_left]
    right = [j for j in right if j not in paired_right]

    pairs += _assign(expected, predicted, left, right)
    pairs.sort()
    matched_left = {i for i, _ in pairs}
    matched_right = {j for _, j in pairs}
    return Alignment(
        pairs=tuple(pairs),
        missed=tuple(i for i in range(len(expected)) if i not in matched_left),
        extra=tuple(j for j in right if j not in matched_right),
        known_gap=tuple(known_gap),
    )
