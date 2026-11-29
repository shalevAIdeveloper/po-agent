"""An eval case on disk: where it is, whether it is private, and its loaded files."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Case:
    name: str
    path: Path
    private: bool
