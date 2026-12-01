"""Resolve Run opening facts for tests without a capability catalog.

The filesystem authority is supplied for the admitted Run, and this fixture
states that no capability listing is installed.
"""

from __future__ import annotations

from perdura.infra.runtime.run_opening_facts import (
    FilesystemRunOpeningFacts,
    RunBoundCapabilityResolver,
)
from perdura.kernel.execution.capability_listing import RunBoundCapabilityListing
from perdura.kernel.run.models import RunRecord


class NoBoundCapabilities(RunBoundCapabilityResolver):
    async def __call__(
        self,
        *,
        run: RunRecord,
    ) -> RunBoundCapabilityListing:
        del run
        return RunBoundCapabilityListing()


def filesystem_run_opening_facts() -> FilesystemRunOpeningFacts:
    """Use the canonical filesystem walk and an empty admitted capability list."""

    return FilesystemRunOpeningFacts(
        capabilities=NoBoundCapabilities(),
    )


__all__ = ["NoBoundCapabilities", "filesystem_run_opening_facts"]
