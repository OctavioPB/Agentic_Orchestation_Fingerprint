"""Unit-test fixtures shared by every module."""

from __future__ import annotations

from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _fresh_rate_limiter() -> Iterator[None]:
    """The limiter is process-global; without a reset, request counts leak between tests."""
    from services.api import rate_limiter

    rate_limiter._windows.clear()  # noqa: SLF001
    yield
    rate_limiter._windows.clear()  # noqa: SLF001
