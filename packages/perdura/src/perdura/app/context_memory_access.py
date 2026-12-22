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
from perdura.kernel.run.models import RunRecord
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


type MemoryCaller = RunRecord | NativeMemoryCaller


def memory_caller_context(caller: MemoryCaller) -> ContextId:
    return (
        caller.context_id
        if isinstance(caller, NativeMemoryCaller)
        else caller.invocation.context_id
    )


class ContextMemoryAccess(Protocol):
    def bind_resource(
        self, target: ContextId, root: Path
    ) -> MemoryFilesystemResource: ...

    async def prepare(
        self,
        run: MemoryCaller,
        target: ContextId,
        resource: MemoryFilesystemResource,
        access: FileAccess,
    ) -> MemoryAccessTarget: ...

    def hold(
        self,
        run: MemoryCaller,
        target: ContextId,
        access: FileAccess,
        *,
        prepared: MemoryAccessTarget,
        resource: MemoryFilesystemResource,
    ) -> AbstractAsyncContextManager[MemoryFilesystemPort]:
        """Hold current source authorization across the actual resource operation."""
        ...

    async def targets(self, run: MemoryCaller) -> tuple[ContextId, ...]:
        """Return local, workspace-root and explicitly granted memory owners."""
        ...

    async def authorize(
        self, run: MemoryCaller, target: ContextId, access: FileAccess
    ) -> ResolvedContext:
        """Recheck live owner/resource access and return the exact configuration."""
        ...
