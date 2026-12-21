"""Which execution path a test Host runs Agent work on, and what has no native form.

The Host reads `PERDURA_EXPERIMENTAL_ASYNC_RUNTIME` when it starts: set to
"1", an inference submits CodeRuns; otherwise a Run executes Steps. A shared
helper that reads a Step, its returned value or its written report asks
`native_execution()` once and reads the matching objects, so its callers do
not branch.

Some Step facts have no native counterpart: a Step's structured prompt
snapshot, its sequence of Step records, or a report addressed by Step number.
A helper asked for one of these on the native path raises
`NoNativeEquivalent`, which names the fact, so the caller is rewritten rather
than fed an invented value.
"""

from __future__ import annotations

import os

NATIVE_EXECUTION_ENVIRONMENT = "PERDURA_EXPERIMENTAL_ASYNC_RUNTIME"


def native_execution() -> bool:
    """Whether a Host started now runs Agent work as Inferences and CodeRuns."""

    return os.environ.get(NATIVE_EXECUTION_ENVIRONMENT) == "1"


class NoNativeEquivalent(AssertionError):
    """A test asked for a Step fact the native path does not have."""

    def __init__(self, fact: str, *, instead: str) -> None:
        super().__init__(
            f"{fact} exists only on the Step path; on the native path, {instead}"
        )


__all__ = [
    "NATIVE_EXECUTION_ENVIRONMENT",
    "NoNativeEquivalent",
    "native_execution",
]
