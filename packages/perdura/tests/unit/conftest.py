"""Unit-test conftest: shared fixtures for unit tests."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from perdura.abi.execution.current_context import set_sandbox_ctx


@pytest.fixture(autouse=True)
def _reset_sandbox_ctx() -> Iterator[None]:
    """Keep the process-global sandbox slot isolated between unit tests."""
    set_sandbox_ctx(None)
    yield
    set_sandbox_ctx(None)
