"""Line alignment: which predicted line is which expected line (M1 PR 7, ADR 0015)."""

from __future__ import annotations

from dataclasses import dataclass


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
