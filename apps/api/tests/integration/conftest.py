"""Fixtures shared by the integration tests: `storage_support`'s, and the worker stack of
test_extract_integration.py (M1 PR 14)."""

from tests.integration.storage_support import env, world
from tests.integration.test_extract_integration import stack

__all__ = ["env", "stack", "world"]
