# Copyright 2026 Steven Cutting

"""Throwaway: proves a red check blocks merging. Never merge this."""


def test_deliberate_failure() -> None:
    """Fail on purpose for ticket 08."""
    expected = 2
    assert len("x") == expected
