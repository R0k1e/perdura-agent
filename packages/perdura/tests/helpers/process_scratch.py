"""The process scratch lease owned by this test process."""

from __future__ import annotations

import atexit
from contextlib import ExitStack

from perdura.infra.runtime.process_scratch import ProcessScratch, open_process_scratch

from helpers.instance_cache import instance_cache_for_tests

_RESOURCES = ExitStack()
atexit.register(_RESOURCES.close)
_PROCESS_SCRATCH = _RESOURCES.enter_context(
    open_process_scratch(instance_cache_for_tests())
)


def process_scratch_for_tests() -> ProcessScratch:
    """Return the process scratch lease this test process holds."""

    return _PROCESS_SCRATCH


__all__ = ["process_scratch_for_tests"]
