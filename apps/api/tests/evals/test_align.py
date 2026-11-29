"""Line alignment (M1 PR 7 T3, ADR 0015, owner decision Q-PR7-3)."""

import itertools
import random
import time
from typing import Any

from app.extraction.schema import PurchaseOrderLine
from evals import align as alignment
from evals import scoring
from evals.align import SIMILARITY_THRESHOLD, align, similarity
from evals.scoring import NotScored
from tests.evals import builders


def _lines(*specs: dict[str, Any]) -> list[PurchaseOrderLine]:
    return [builders.parse_line(spec) for spec in specs]


def _three() -> list[PurchaseOrderLine]:
    return _lines(builders.line(1), builders.line(2), builders.line(3))


def test_identical_lines_align_one_to_one() -> None:
    lines = _three()
    result = align(lines, lines)
    assert result.pairs == ((0, 0), (1, 1), (2, 2))
    assert result.missed == result.extra == result.known_gap == ()


def test_swapped_order_aligns_by_content() -> None:
    expected = _three()
    predicted = [expected[2], expected[0], expected[1]]

    result = align(expected, predicted)

    assert result.pairs == ((0, 1), (1, 2), (2, 0))


def test_swapped_order_without_line_numbers_aligns_by_content() -> None:
    expected = _lines(*(builders.line(n, line_no=None) for n in (1, 2, 3)))
    predicted = [expected[1], expected[2], expected[0]]

    assert align(expected, predicted).pairs == ((0, 2), (1, 0), (2, 1))


def test_a_missed_line_is_unmatched_and_scores_each_non_null_field_missed() -> None:
    expected = _three()
    predicted = [expected[0], expected[2]]

    result = align(expected, predicted)

    assert result.pairs == ((0, 0), (2, 1))
    assert result.missed == (1,)
    truth = builders.extraction([builders.line(n) for n in (1, 2, 3)])
    guess = builders.extraction([builders.line(1), builders.line(3)])
    fields = scoring.score_fields(truth, guess, result, NotScored())
    missed = [f.path for f in fields if f.outcome == "missed"]
    assert len(missed) == builders.LINE_SCORED
    assert {p.split(".")[1] for p in missed} == {"1"}


def test_an_extra_line_lowers_line_precision_only() -> None:
    truth = builders.extraction([builders.line(n) for n in (1, 2, 3)])
    guess = builders.extraction([builders.line(n) for n in (1, 2, 3, 4)])

    result = align(truth.lines, guess.lines)
    fields = scoring.score_fields(truth, guess, result, NotScored())
    counts = scoring.count(fields, result, len(truth.lines))

    assert result.extra == (3,)
    assert counts.line_recall == 1
    assert counts.line_precision() == scoring.ratio(3, 4)
    assert counts.line_field_accuracy == 1
    assert counts.invented == 0  # an extra line's fields have no truth: never "invented"
    assert counts.lines_extra == 1


def test_a_known_gap_line_is_taken_out_first_and_counted_apart() -> None:
    expected = _three()
    gap = builders.parse_line(builders.line(None, raw_text="Subtotal page 1 | 27120.7"))
    predicted = [expected[0], gap, expected[1], expected[2]]

    result = align(expected, predicted, ["Subtotal  page 1 | 27120.7"])

    assert result.known_gap == (1,)
    assert result.extra == ()
    assert result.pairs == ((0, 0), (1, 2), (2, 3))
    counts = scoring.count([], result, 3)
    assert counts.lines_known_gap == 1
    assert counts.line_f1() == 1  # gated: the known gap is left out
    assert counts.line_f1(with_known_gap=True) == scoring.ratio(6, 7)


def test_a_known_gap_text_takes_out_as_many_lines_as_it_is_listed() -> None:
    gap = builders.parse_line(builders.line(None, raw_text="Subtotal | 10.00"))
    result = align(_three(), [*_three(), gap, gap], ["Subtotal | 10.00"])

    assert result.known_gap == (3,)
    assert result.extra == (4,)


def test_a_shifted_line_numbering_falls_back_to_similarity() -> None:
    expected = _three()
    # The model numbered from 2: line_no pairs would be all wrong.
    predicted = _lines(*(builders.line(n, line_no=n + 1) for n in (1, 2, 3)))

    result = align(expected, predicted)

    assert result.pairs == ((0, 0), (1, 1), (2, 2))


def test_a_line_number_pair_under_the_threshold_is_not_accepted() -> None:
    expected = _lines(builders.line(1))
    other = builders.line(1, customer_part_number="ZZ-9", description="Something else", qty="7")
    predicted = _lines(other)

    assert similarity(expected[0], predicted[0]) < SIMILARITY_THRESHOLD
    result = align(expected, predicted)
    assert result.pairs == ()
    assert result.missed == (0,)
    assert result.extra == (0,)


def test_duplicate_line_numbers_are_aligned_by_content() -> None:
    expected = _lines(builders.line(1), builders.line(2, line_no=1), builders.line(3))
    predicted = [expected[1], expected[0], expected[2]]

    result = align(expected, predicted)

    assert result.pairs == ((0, 1), (1, 0), (2, 2))


def test_part_number_or_description_alone_is_enough_but_qty_alone_is_not() -> None:
    base = builders.parse_line(builders.line(1))
    by_part = builders.parse_line(builders.line(9, description="Unrelated words", qty="5"))
    by_part = by_part.model_copy(update={"customer_part_number": "AB-1"})
    by_text = builders.parse_line(builders.line(9, customer_part_number=None, qty="5"))
    by_text = by_text.model_copy(update={"description": "Widget 1"})
    by_qty = builders.parse_line(
        builders.line(9, customer_part_number="QQ", description="Nothing alike")
    )

    assert similarity(base, by_part) >= SIMILARITY_THRESHOLD
    assert similarity(base, by_text) >= SIMILARITY_THRESHOLD
    assert similarity(base, by_qty) < SIMILARITY_THRESHOLD
    # A part number in the other part-number field still counts for alignment.
    moved = base.model_copy(update={"customer_part_number": None, "vendor_part_number": "AB-1"})
    assert similarity(base, moved) >= 1


def test_neighbouring_lines_of_one_order_never_pair() -> None:
    one, two = _lines(builders.line(1), builders.line(2))
    assert similarity(one, two) < SIMILARITY_THRESHOLD


def test_the_assignment_never_trades_a_valid_pair_for_two_invalid_ones() -> None:
    # (e0, p1) is valid (same part number, 1.0); (e0, p0) 0.75 and (e1, p1) 0.67 are not,
    # but add up to more: raw sums would pick them and lose the valid pair.
    e0 = builders.line(None, customer_part_number="AB-1", description="alpha beta gamma delta")
    e1 = builders.line(None, customer_part_number="E-1", description="zulu yankee xray", qty="5")
    p0 = builders.line(None, customer_part_number="X-0", description="alpha beta gamma", qty="3")
    p1 = builders.line(None, customer_part_number="AB-1", description="zulu yankee", qty="7")
    expected, predicted = _lines(e0, e1), _lines(p0, p1)
    raw = [[similarity(e, p) for p in predicted] for e in expected]
    assert raw[0][1] == 1.0
    assert raw[0][0] + raw[1][1] > raw[0][1] + raw[1][0]

    result = align(expected, predicted)

    assert result.pairs == ((0, 1),)
    assert result.missed == (1,)
    assert result.extra == (0,)


def test_a_null_description_uses_the_raw_text() -> None:
    note = builders.line(None, raw_text="Call before delivery", line_type="comment")
    note.update(customer_part_number=None, description="Call before delivery", qty=None)
    from_sheet = {**note, "description": None}  # PR 5: a note in an unmapped column

    result = align(_lines(note), _lines(from_sheet))

    assert result.pairs == ((0, 0),)


def test_ties_break_by_position_deterministically() -> None:
    same = builders.line(1, line_no=None)
    expected = _lines(same, same, same)
    predicted = _lines(same, same, same)

    for _ in range(3):
        assert align(expected, predicted).pairs == ((0, 0), (1, 1), (2, 2))


def test_more_predicted_than_expected_and_the_reverse() -> None:
    expected = _three()
    many = [*_three(), *_lines(builders.line(7, description="Gasket 7", customer_part_number="G7"))]

    assert align(expected, many).extra == (3,)
    assert align(many, expected).missed == (3,)
    assert align([], expected).extra == (0, 1, 2)
    assert align(expected, []).missed == (0, 1, 2)


def test_the_hungarian_assignment_is_optimal_on_small_matrices() -> None:
    rng = random.Random(7)
    for _ in range(40):
        rows, columns = rng.randint(1, 5), rng.randint(1, 5)
        flip = rows > columns
        if flip:
            rows, columns = columns, rows
        cost = [
            [rng.choice([0.0, 0.5, 1.0, 1.5, 2.0, 3.0]) for _ in range(columns)]
            for _ in range(rows)
        ]
        found = alignment._hungarian(cost)
        assert len(set(found)) == rows
        best = min(
            sum(cost[r][c] for r, c in enumerate(perm))
            for perm in itertools.permutations(range(columns), rows)
        )
        assert sum(cost[r][c] for r, c in enumerate(found)) == best


def _long(count: int, *, numbered: bool) -> list[PurchaseOrderLine]:
    return _lines(
        *(
            builders.line(
                n,
                line_no=n if numbered else None,
                description=f"Item {n} steel bracket size {n % 7}",
                customer_part_number=f"P-{n:05d}",
            )
            for n in range(1, count + 1)
        )
    )


def test_a_60_line_sheet_with_shifted_numbers_aligns_fully() -> None:
    expected = _long(60, numbered=True)
    predicted = [line.model_copy(update={"line_no": (line.line_no or 0) + 1}) for line in expected]
    predicted.reverse()

    started = time.perf_counter()
    result = align(expected, predicted)
    assert time.perf_counter() - started < 10

    assert result.pairs == tuple((i, 59 - i) for i in range(60))


def test_the_row_cap_stays_fast_by_line_number_and_by_the_greedy_pass() -> None:
    # 2,000 rows (the parser's cap) with line numbers: step 2 pairs them all.
    expected = _long(2000, numbered=True)
    started = time.perf_counter()
    assert len(align(expected, expected).pairs) == 2000
    # Over HUNGARIAN_MAX unnumbered lines: the greedy pass, still one to one.
    unnumbered = _long(alignment.HUNGARIAN_MAX + 50, numbered=False)
    result = align(unnumbered, list(reversed(unnumbered)))
    n = len(unnumbered)
    assert result.pairs == tuple((i, n - 1 - i) for i in range(n))
    assert time.perf_counter() - started < 45
