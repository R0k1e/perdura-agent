"""Prepare authorized memory and retain a Run's admitted physical directories."""

from dataclasses import dataclass
from typing import Protocol

from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.context_workspace import CurrentRunFilesystem
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.run.models import RunRecord


class RunMemoryBinding(Protocol):
    async def binding(self, run: RunRecord) -> object: ...


@dataclass(frozen=True)
class ContextRunFilesystem:
    memory: RunMemoryBinding
    filesystems: CurrentRunFilesystem
    coordinator: ContextAdmissionCoordinator

    async def __call__(self, *, run: RunRecord) -> ContextFilesystemProjection:
        # Binding owns its own authorization holds; never invoke it inside this hold.
        await self.memory.binding(run)
        async with self.coordinator.hold():
            projection = await self.filesystems.authorized_projection_held(run)
            self.filesystems.provision_run_directories_held(run)
            return projection
