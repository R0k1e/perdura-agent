"""The fixed live test execution mode and retained test diagnostics."""

from __future__ import annotations


def native_execution() -> bool:
    """A live Host runs Inferences and CodeRuns unconditionally.

    Migration members can still call this while their conditional scripts are
    consolidated. Retained Step evidence is selected explicitly by its record.
    """

    return True


class NoNativeEquivalent(AssertionError):
    """A test asked for a Step fact the native path does not have."""

    def __init__(self, fact: str, *, instead: str) -> None:
        super().__init__(
            f"{fact} exists only on the Step path; on the native path, {instead}"
        )


__all__ = [
    "NoNativeEquivalent",
    "native_execution",
]
