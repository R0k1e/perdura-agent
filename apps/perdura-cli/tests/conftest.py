"""Own process-wide logging installed by in-process CLI invocations."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from loguru import logger


@pytest.fixture(autouse=True)
def retire_cli_process_logging() -> Iterator[None]:
    """Give the next test the logging that stood before this one.

    An in-process CLI call binds Loguru sinks to this test's stderr and sends
    every library's records to Loguru. Left behind, later tests of the same
    worker would read library records as the product's own. The handlers pytest
    keeps on the root logger are its own and stay.
    """

    root = logging.getLogger()
    level = root.level
    libraries = [
        (named, list(named.handlers), named.level, named.propagate)
        for named in tuple(root.manager.loggerDict.values())
        if isinstance(named, logging.Logger)
    ]
    try:
        yield
    finally:
        logger.configure(handlers=[], patcher=lambda _record: None)
        for handler in tuple(root.handlers):
            if type(handler).__module__.startswith("perdura."):
                root.removeHandler(handler)
        root.setLevel(level)
        for named, handlers, named_level, propagate in libraries:
            named.handlers[:] = handlers
            named.setLevel(named_level)
            named.propagate = propagate
