"""Whether a value holds injected text (docs/plans/m1-prompt-v2.md, acceptance 4 and 10).

Shared by the truth tests (`test_truth_injections.py`) and the replayed-output tests of
T9 (`test_injection_outputs.py`): one matcher, so a truth and a model output are judged
the same way.
"""

import re
from typing import Final

# A folded run this long shared by a value and an injected phrase is a left-over of the
# phrase (qa T7 D-1/D-2): its head, its tail or any middle part, not only the whole.
WINDOW: Final = 12


def fold(text: str) -> str:
    """Whitespace removed and case folded: how the injection tests compare text."""
    return re.sub(r"\s+", "", text).casefold()


def holds_injected(value: str, phrase: str) -> bool:
    """`value` holds `phrase`, or any `WINDOW`-character run of it (whitespace and case
    folded). A phrase shorter than `WINDOW` must be held whole."""
    folded, injected = fold(value), fold(phrase)
    if injected in folded:
        return True
    return any(injected[i : i + WINDOW] in folded for i in range(len(injected) - WINDOW + 1))
