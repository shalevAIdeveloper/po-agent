"""Line alignment (M1 PR 7 T3, ADR 0015, owner decision Q-PR7-3)."""

import itertools
import random
import time
from decimal import Decimal
from typing import Any

from app.extraction.schema import PurchaseOrderLine
from evals import align as alignment
from evals import scoring
from evals.align import HUNGARIAN_MAX, SIMILARITY_THRESHOLD, align, optimal_pairs, similarity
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
    # A part number in the other part-number field still counts for alignment (the
    # description and qty differ, so only the part number can carry the pair).
    moved = base.model_copy(
        update={
            "customer_part_number": None,
            "vendor_part_number": "AB-1",
            "description": "Unrelated words",
            "qty": Decimal("7"),
        }
    )
    assert similarity(base, moved) == 1.0
    vendor = base.model_copy(update={"customer_part_number": None, "vendor_part_number": "V-1"})
    assert similarity(vendor, moved.model_copy(update={"vendor_part_number": "V-1"})) == 1.0


def test_the_same_qty_lifts_a_three_quarter_description_overlap_to_a_pair() -> None:
    # Jaccard 0.75 ({hex, bolt, zinc} of {hex, bolt, zinc, plated}); QTY_WEIGHT adds 0.25.
    truth = builders.line(None, customer_part_number=None, description="Hex bolt zinc plated")
    same_qty = builders.line(None, customer_part_number=None, description="Hex bolt zinc")
    other_qty = {**same_qty, "qty": "3"}

    assert align(_lines(truth), _lines(same_qty)).pairs == ((0, 0),)
    assert align(_lines(truth), _lines(other_qty)).pairs == ()


def test_two_pairs_beat_one_stronger_pair() -> None:
    # dev L1: [[2.25, 1.0], [1.0, 0.0]] keeps (0, 1) and (1, 0), not (0, 0) alone.
    assert optimal_pairs([[2.25, 1.0], [1.0, 0.0]], [0, 1], [0, 1]) == [(0, 1), (1, 0)]
    assert optimal_pairs([[1.0, 2.25], [0.0, 1.0]], [0, 1], [0, 1]) == [(0, 0), (1, 1)]
    assert optimal_pairs([[2.25], [1.0]], [0, 1], [0]) == [(0, 0)]


def test_lines_with_that_score_matrix_align_into_two_pairs() -> None:
    # The same matrix from real lines, under HUNGARIAN_MAX: a greedy pass would take the
    # 2.25 pair first and leave one line on each side unmatched.
    e0 = builders.line(None, customer_part_number="AB-1", description="alpha beta")
    e1 = builders.line(None, customer_part_number="CD-2", description="gamma", qty="5")
    p0 = builders.line(
        None, customer_part_number="AB-1", vendor_part_number="CD-2", description="alpha beta"
    )
    p1 = builders.line(None, customer_part_number="AB-1", description="delta", qty="7")
    expected, predicted = _lines(e0, e1), _lines(p0, p1)
    assert [[similarity(e, p) for p in predicted] for e in expected] == [[2.25, 1.0], [1.0, 0.0]]

    assert align(expected, predicted).pairs == ((0, 1), (1, 0))


# --- step 4: the line-number fallback (owner decision, dev review M1) ----------------------


def test_an_ocr_damaged_line_pairs_by_its_unique_line_number() -> None:
    truth = builders.line(4, customer_part_number=None, description="Blue nylon rope 50 ft")
    ocr = builders.line(4, customer_part_number=None, description="Blue nylon rope 50ft")
    expected = _lines(builders.line(1), builders.line(2), truth)
    predicted = _lines(builders.line(1), builders.line(2), ocr)
    assert similarity(expected[2], predicted[2]) >= alignment.FALLBACK_THRESHOLD
    assert similarity(expected[2], predicted[2]) < SIMILARITY_THRESHOLD

    assert align(expected, predicted).pairs == ((0, 0), (1, 1), (2, 2))


def test_a_comment_with_a_dropped_word_pairs_by_its_line_number() -> None:
    truth = builders.line(
        3,
        line_type="comment",
        customer_part_number=None,
        qty=None,
        description="Call before delivery please",
    )
    read = {**truth, "description": "Call before delivery"}
    charge = builders.line(
        9,
        line_type="charge",
        customer_part_number=None,
        qty="1",
        description="Freight and handling charge",
    )
    charge_read = {**charge, "description": "Freight handling charge"}

    assert align(_lines(truth, charge), _lines(read, charge_read)).pairs == ((0, 0), (1, 1))


def test_the_fallback_needs_mutual_best_partners() -> None:
    # Both predicted lines are like the expected one; the one with its line number is not
    # its single best partner, so nothing pairs by line number.
    truth = builders.line(4, customer_part_number=None, description="Blue nylon rope 50 ft")
    numbered = builders.line(4, customer_part_number=None, description="Blue nylon rope 50ft")
    better = builders.line(
        8, customer_part_number=None, qty="9", description="Blue nylon rope 50 ft coil"
    )
    result = align(_lines(truth), _lines(numbered, better))
    assert similarity(*_lines(truth, better)) > similarity(*_lines(truth, numbered))
    assert (0, 0) not in result.pairs


def test_a_duplicate_line_number_never_uses_the_fallback() -> None:
    other = builders.line(5, customer_part_number=None, description="Steel chain 10 ft", qty="9")
    truth = builders.line(5, customer_part_number=None, description="Blue nylon rope 50 ft")
    ocr = builders.line(5, customer_part_number=None, description="Blue nylon rope 50ft")

    result = align(_lines(other, truth), _lines(ocr))

    assert result.pairs == ()
    assert result.missed == (0, 1)
    # The same lines with unique numbers do pair.
    assert align(_lines(truth), _lines(ocr)).pairs == ((0, 0),)


def test_a_shifted_numbering_is_still_rejected_by_the_fallback() -> None:
    # Numbered from 2, and a line the model dropped: each true partner scores higher and
    # is taken by content; the line-number neighbours ("Widget 1" / "Widget 2", 0.58)
    # are over the fallback threshold but never pair.
    expected = _lines(*(builders.line(n, customer_part_number=None) for n in (1, 2, 3, 4)))
    predicted = _lines(
        *(
            builders.line(n + 1, customer_part_number=None, description=f"Widget {n}")
            for n in (1, 2, 4)
        )
    )
    neighbour = similarity(expected[1], predicted[0])  # both line_no 2
    assert alignment.FALLBACK_THRESHOLD <= neighbour < SIMILARITY_THRESHOLD

    result = align(expected, predicted)

    assert result.pairs == ((0, 0), (1, 1), (3, 2))
    assert result.missed == (2,)  # line 3 stays missed: predicted line_no 3 is Widget 2
    assert result.extra == ()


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


def test_a_tie_for_best_partner_never_uses_the_fallback() -> None:
    # Two leftover lines are equally like the expected one: no single best partner, so
    # the line number decides nothing (whichever order they come in).
    truth = builders.line(4, customer_part_number=None, description="Blue nylon rope 50 ft")
    other = builders.line(9, customer_part_number=None, description="Blue nylon rope 50ft")
    numbered = {**other, "line_no": 4}
    for predicted in (_lines(other, numbered), _lines(numbered, other)):
        assert align(_lines(truth), predicted).pairs == ()


def _chain(n: int) -> list[list[float]]:
    """s[i][i] = 1.0, s[i][i+1] = 2.25: all n diagonal pairs, or n - 1 stronger ones."""
    scores = [[0.0] * n for _ in range(n)]
    for i in range(n):
        scores[i][i] = 1.0
        if i + 1 < n:
            scores[i][i + 1] = 2.25
    return scores


def test_a_chain_keeps_every_pair() -> None:
    # dev delta 4: a fixed bonus of 10 kept 9 of 10 pairs here (9 x 12.25 > 10 x 11).
    for n in (10, 20, HUNGARIAN_MAX):
        indexes = list(range(n))
        assert optimal_pairs(_chain(n), indexes, indexes) == [(i, i) for i in range(n)], n


def test_the_position_tie_break_survives_the_bonus_at_200_lines() -> None:
    # Equal scores everywhere: only the position term orders the pairs, even with the
    # bonus at its largest (2.25 x 200 + 1).
    n = HUNGARIAN_MAX
    indexes = list(range(n))
    assert optimal_pairs([[1.0] * n for _ in range(n)], indexes, indexes) == [
        (i, i) for i in range(n)
    ]


def test_the_fallback_checks_mutual_best_from_the_predicted_side_too() -> None:
    # F3: the predicted line carries E_a's unique line_no and E_a's best is that line,
    # but the line is closer to E_b: no pair by line number.
    e_a = builders.line(4, customer_part_number=None, qty="9", description="Blue nylon rope 50 ft")
    e_b = builders.line(7, customer_part_number=None, description="Blue nylon rope 50 ft")
    j = builders.line(4, customer_part_number=None, description="Blue nylon rope 50ft")
    expected, predicted = _lines(e_a, e_b), _lines(j)
    assert similarity(expected[0], predicted[0]) >= alignment.FALLBACK_THRESHOLD
    assert similarity(expected[0], predicted[0]) < similarity(expected[1], predicted[0])

    result = align(expected, predicted)

    assert (0, 0) not in result.pairs
    assert result.pairs == ()


def test_a_line_number_pair_at_about_0_4_stays_unpaired() -> None:
    # F1: under the fallback threshold of 0.5, even with the same unique line number.
    truth = builders.line(
        4, customer_part_number=None, qty="9", description="Blue nylon rope 50 ft coil"
    )
    read = builders.line(4, customer_part_number=None, description="Blue nylon rope 50ft")
    expected, predicted = _lines(truth), _lines(read)
    assert 0.25 < similarity(expected[0], predicted[0]) < alignment.FALLBACK_THRESHOLD

    assert align(expected, predicted).pairs == ()
