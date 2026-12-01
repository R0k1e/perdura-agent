"""Resolve declared inputs, the shared workspace inventory, Skills and MCP servers.

The bounded workdir traversal reads each directory once. A present file is
filesystem evidence; it does not become a declared input resource.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.infra.runtime.sandbox.workdir_traversal import walk_workdir
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.goal import ContextGoalSignature
from perdura.kernel.execution.capability_listing import RunBoundCapabilityListing
from perdura.kernel.execution.input_listing import RunInputListing
from perdura.kernel.execution.opening_facts import RunOpeningFacts
from perdura.kernel.execution.workdir_listing import bound_workdir_listing
from perdura.kernel.run.models import RunRecord


class RunBoundCapabilityResolver(Protocol):
    async def __call__(self, *, run: RunRecord) -> RunBoundCapabilityListing: ...


@dataclass(frozen=True)
class FilesystemRunOpeningFacts:
    capabilities: RunBoundCapabilityResolver

    async def __call__(
        self,
        *,
        run: RunRecord,
        goal_signature: ContextGoalSignature,
        filesystem: ContextFilesystemProjection,
    ) -> RunOpeningFacts:
        if (filesystem.context_id, filesystem.run_id) != (
            run.invocation.context_id,
            run.invocation.run_id,
        ):
            raise ValueError("Opening facts require the exact admitted Run filesystem")
        snapshot = walk_workdir(str(filesystem.workdir))
        return RunOpeningFacts(
            inputs=RunInputListing(
                input_resource_ids=tuple(str(item) for item in goal_signature.inputs)
            ),
            workdir=bound_workdir_listing(
                files=snapshot.files.keys(),
                directories=snapshot.directories,
                truncated=snapshot.truncated,
            ),
            capabilities=await self.capabilities(run=run),
        )


__all__ = [
    "FilesystemRunOpeningFacts",
    "RunBoundCapabilityResolver",
]
