"""Memory access combines workspace membership and explicit source grants."""

from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.memory_provider import (
    MemoryAccessTarget,
    MemoryFilesystemPort,
    MemoryFilesystemResource,
)
from perdura.kernel.context.code_run_state import InferenceAdmission
from perdura.kernel.context.resolution import ResolvedContext
from perdura.primitive.identities import ContextId, MessageId, OperationId


@dataclass(frozen=True)
class NativeMemoryCaller:
    """The admitted inference or exact call of code that reads a memory view."""

    context_id: ContextId
    configuration: ResolvedContext
    permission_goal_epoch: int
    security: RequestFlags
    inference: InferenceAdmission | None
    operation_id: OperationId | None = None
    claim_id: MessageId | None = None


@dataclass(frozen=True)
class MemoryTargets:
    owners: tuple[ContextId, ...]
    # Whether a Context that may share its memory could not be read.
    incomplete: bool


class ContextMemoryAccess(Protocol):
    def bind_resource(
        self, target: ContextId, root: Path
    ) -> MemoryFilesystemResource: ...

    async def prepare(
        self,
        run: NativeMemoryCaller,
        target: ContextId,
        resource: MemoryFilesystemResource,
        access: FileAccess,
    ) -> MemoryAccessTarget: ...

    def hold(
        self,
        run: NativeMemoryCaller,
        target: ContextId,
        access: FileAccess,
        *,
        prepared: MemoryAccessTarget,
        resource: MemoryFilesystemResource,
    ) -> AbstractAsyncContextManager[MemoryFilesystemPort]:
        """Hold current source authorization across the actual resource operation."""
        ...

    async def targets(self, run: NativeMemoryCaller) -> MemoryTargets:
        """Return local, workspace-root and explicitly granted memory owners."""
        ...

    async def authorize(
        self, run: NativeMemoryCaller, target: ContextId, access: FileAccess
    ) -> ResolvedContext:
        """Recheck live owner/resource access and return the exact configuration."""
        ...
