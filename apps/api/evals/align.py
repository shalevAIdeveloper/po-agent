"""Line alignment: which predicted line is which expected line (M1 PR 7, ADR 0015).

In this order (docs/plans/m1-pr7.md, owner decision Q-PR7-3):
1. Known-gap lines: predicted lines whose normalized `raw_text` is one of the case's
   `meta.known_gap_raw_texts` are taken out first (a multiset: each text takes out at
   most as many lines as it is listed). They are reported, never gated.
2. Line numbers: a non-null `line_no` that is unique on both sides pairs its two lines,
   but only if their similarity reaches the threshold, so a shifted numbering can't
   misalign everything.
3. The rest by optimal assignment (Hungarian, no scipy): the most pairs at or above the
   threshold first, the highest total similarity next, position as the tie-break. Above
   `HUNGARIAN_MAX` lines left on a side, a deterministic greedy pass replaces it (worst
   case 2,000 rows).
4. Line-number fallback (owner decision, dev review M1): leftover lines sharing a
   `line_no` unique on both sides pair when their similarity is at least
   `FALLBACK_THRESHOLD` and each is the other's single best leftover partner.

`meta.not_scored` never changes the alignment: every field takes part in it.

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
# Step 4 only: a shared unique line number plus mutual best partners (dev review M1).
FALLBACK_THRESHOLD: Final = 0.5
QTY_WEIGHT: Final = 0.25
HUNGARIAN_MAX: Final = 200
# The highest similarity a pair can have: part number + Jaccard 1 + qty.
MAX_SIMILARITY: Final = 2.0 + QTY_WEIGHT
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


def optimal_pairs(
    scores: list[list[float]], left: Sequence[int], right: Sequence[int]
) -> list[tuple[int, int]]:
    """Pairs (a, b) of matrix indexes, every one at or above the threshold.

    Optimal assignment (Hungarian) when both sides have at most `HUNGARIAN_MAX` lines, a
    deterministic greedy pass above. A valid pair is worth a bonus plus its score and an
    invalid one nothing. The bonus is above the largest total score any assignment of
    the matrix can reach (`MAX_SIMILARITY` times the smaller side, plus 1), so one more
    pair always beats any gain in total score: the number of pairs comes first and the
    total score second (dev L1; a chain of 1.0 diagonal and 2.25 off-diagonal pairs
    keeps every pair, dev delta 4), and the assignment can't trade a valid pair for two
    invalid ones. Position (`left` / `right`: the line indexes) breaks ties.
    """
    if not scores or not scores[0]:
        return []
    rows, columns = len(scores), len(scores[0])
    bonus = MAX_SIMILARITY * min(rows, columns) + 1.0

    def value(a: int, b: int) -> float:
        if scores[a][b] < SIMILARITY_THRESHOLD:
            return 0.0
        return bonus + scores[a][b] - _POSITION_EPSILON * abs(left[a] - right[b])

    pairs: list[tuple[int, int]] = []
    if max(rows, columns) <= HUNGARIAN_MAX:
        if rows > columns:
            cost = [[-value(a, b) for a in range(rows)] for b in range(columns)]
            pairs = [(a, b) for b, a in enumerate(_hungarian(cost))]
        else:
            cost = [[-value(a, b) for b in range(columns)] for a in range(rows)]
            pairs = list(enumerate(_hungarian(cost)))
    else:
        candidates = sorted(
            ((a, b) for a in range(rows) for b in range(columns) if value(a, b) > 0),
            key=lambda ab: (-value(*ab), left[ab[0]], right[ab[1]]),
        )
        taken_a: set[int] = set()
        taken_b: set[int] = set()
        for a, b in candidates:
            if a not in taken_a and b not in taken_b:
                taken_a.add(a)
                taken_b.add(b)
                pairs.append((a, b))
    return sorted((a, b) for a, b in pairs if scores[a][b] >= SIMILARITY_THRESHOLD)


def _assign(
    expected: Sequence[PurchaseOrderLine],
    predicted: Sequence[PurchaseOrderLine],
    left: list[int],
    right: list[int],
) -> list[tuple[int, int]]:
    if not left or not right:
        return []
    scores = [[similarity(expected[i], predicted[j]) for j in right] for i in left]
    return [(left[a], right[b]) for a, b in optimal_pairs(scores, left, right)]


def _unique_line_numbers(lines: Sequence[PurchaseOrderLine], indexes: list[int]) -> dict[int, int]:
    found = Counter(lines[i].line_no for i in indexes if lines[i].line_no is not None)
    return {
        number: i
        for i in indexes
        if (number := lines[i].line_no) is not None and found[number] == 1
    }


def _line_number_fallback(
    expected: Sequence[PurchaseOrderLine],
    predicted: Sequence[PurchaseOrderLine],
    numbers_left: dict[int, int],
    numbers_right: dict[int, int],
    left: list[int],
    right: list[int],
) -> list[tuple[int, int]]:
    """Owner decision (dev review M1): leftover lines that share a `line_no` unique on
    both sides pair when their similarity is at least `FALLBACK_THRESHOLD` and each is
    the other's single best partner among the leftovers. This keeps an OCR'd line
    ("50 ft" read as "50ft") or a comment with a dropped word, and still rejects a shifted
    numbering: there the true partner scores higher and the assignment already took it."""
    if not left or not right:
        return []
    scores = {(i, j): similarity(expected[i], predicted[j]) for i in left for j in right}

    def single_best(candidates: list[tuple[float, int]]) -> int | None:
        ranked = sorted(candidates, reverse=True)
        if len(ranked) > 1 and ranked[0][0] == ranked[1][0]:
            return None  # a tie: no single best partner
        return ranked[0][1]

    pairs = []
    leftover_left, leftover_right = set(left), set(right)
    for number, i in numbers_left.items():
        j = numbers_right.get(number)
        if i not in leftover_left or j is None or j not in leftover_right:
            continue
        if scores[(i, j)] < FALLBACK_THRESHOLD:
            continue
        best_for_i = single_best([(scores[(i, b)], b) for b in right])
        best_for_j = single_best([(scores[(a, j)], a) for a in left])
        if best_for_i == j and best_for_j == i:
            pairs.append((i, j))
    return pairs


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
    candidates = list(right)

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

    def leftovers() -> tuple[list[int], list[int]]:
        paired_left = {i for i, _ in pairs}
        paired_right = {j for _, j in pairs}
        return (
            [i for i in range(len(expected)) if i not in paired_left],
            [j for j in candidates if j not in paired_right],
        )

    left, right = leftovers()
    pairs += _assign(expected, predicted, left, right)
    left, right = leftovers()
    pairs += _line_number_fallback(
        expected, predicted, by_number_left, by_number_right, left, right
    )
    pairs.sort()
    left, right = leftovers()
    return Alignment(
        pairs=tuple(pairs),
        missed=tuple(left),
        extra=tuple(right),
        known_gap=tuple(known_gap),
    )
