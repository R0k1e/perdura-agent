"""Memory access combines workspace membership and explicit source grants."""

from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFilesystemPort,
    MemoryFilesystemResource,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId


class ContextMemoryAccess(Protocol):
    def bind_resource(
        self, target: ContextId, root: Path
    ) -> MemoryFilesystemResource: ...

    async def prepare(
        self,
        run: RunRecord,
        target: ContextId,
        resource: MemoryFilesystemResource,
        access: FileAccess,
    ) -> MemoryAccessTarget: ...

    def hold(
        self,
        run: RunRecord,
        target: ContextId,
        access: FileAccess,
        *,
        prepared: MemoryAccessTarget,
        resource: MemoryFilesystemResource,
    ) -> AbstractAsyncContextManager[MemoryFilesystemPort]:
        """Hold current source authorization across the actual resource operation."""
        ...

    async def targets(self, run: RunRecord) -> tuple[ContextId, ...]:
        """Return local, workspace-root and explicitly granted memory owners."""
        ...

    async def authorize(
        self, run: RunRecord, target: ContextId, access: FileAccess
    ) -> ResolvedContext:
        """Recheck live owner/resource access and return the exact configuration."""
        ...
