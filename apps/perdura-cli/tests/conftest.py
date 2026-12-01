"""Own process-wide logging installed by in-process CLI invocations."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from loguru import logger


@pytest.fixture(autouse=True)
def retire_cli_process_logging() -> Iterator[None]:
    """Release sinks bound to this test's stderr before the next test logs."""
    try:
        yield
    finally:
        logger.remove()
