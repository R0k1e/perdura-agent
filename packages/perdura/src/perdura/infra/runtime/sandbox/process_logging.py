"""Process logging policy for the isolated Sandbox subprocess.

The child owns no file sink and no diagnosis archive: its stderr is the
transport, and the parent re-logs each line under the owning Task. It therefore
configures only what the Host cannot configure for it — the level it emits at —
using the same vocabulary the Host resolves from.
"""

from __future__ import annotations

import logging
import os
import sys

from loguru import logger
from perdura.primitive.logging import (
    DEFAULT_DEPENDENCY_LOG_LEVEL,
    PERDURA_LOG_LEVEL_ENV,
    normalize_log_level,
    severity_rank,
)


def configure_sandbox_process_logging() -> None:
    level = normalize_log_level(os.environ.get(PERDURA_LOG_LEVEL_ENV))
    logger.remove()
    logger.add(sys.stderr, level=level, backtrace=False, diagnose=False)
    # Third-party records reach stderr through the standard library's
    # last-resort handler, so the root level alone enforces the dependency floor
    # without a second interceptor in the child.
    logging.getLogger().setLevel(severity_rank(DEFAULT_DEPENDENCY_LOG_LEVEL))


__all__ = ["configure_sandbox_process_logging"]
