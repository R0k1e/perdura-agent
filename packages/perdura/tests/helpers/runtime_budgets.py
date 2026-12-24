"""Shared observation backstops and declared runtime limits for tests."""

from __future__ import annotations

from typing import Final

# Shared observation backstop. Readiness and terminal-state helpers return as
# soon as their public condition settles. Keep this below the enclosing test
# bound so a missing observation yields a useful assertion.
RUNTIME_OBSERVATION_BUDGET_SECONDS: Final = 300.0

# A file notification wait begins after the Step has started and written its
# file, so it uses a shorter backstop than runtime admission and execution.
FILE_NOTIFICATION_BACKSTOP_SECONDS: Final = 120.0

__all__ = [
    "FILE_NOTIFICATION_BACKSTOP_SECONDS",
    "RUNTIME_OBSERVATION_BUDGET_SECONDS",
]
