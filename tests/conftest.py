# Copyright 2026 Steven Cutting
"""Shared pytest configuration."""

import pytest


@pytest.fixture(scope="session")
def anyio_backend() -> str:
    """Run async tests on asyncio, the only backend smolquint ships."""
    return "asyncio"
