"""The registry: every committed case, once. `fixtures/<name>/` must match it exactly."""

from evals.generate.cases import (
    emails,
    injections,
    pdf_clean,
    pdf_special,
    scans,
    sheets,
    sheets_hidden,
    sheets_layout,
    sheets_text,
)
from evals.generate.spec import Case

CASES: tuple[Case, ...] = (
    *pdf_clean.CASES,
    *pdf_special.CASES,
    *scans.CASES,
    *emails.CASES,
    *sheets.CASES,
    *sheets_layout.CASES,
    *sheets_hidden.CASES,
    *sheets_text.CASES,
    *injections.CASES,
)


def by_name() -> dict[str, Case]:
    found: dict[str, Case] = {}
    for case in CASES:
        if case.name in found:
            raise ValueError(f"duplicate case name: {case.name}")
        found[case.name] = case
    return found
