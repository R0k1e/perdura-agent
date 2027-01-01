"""Read the same resident Context memory provider the execution graph owns."""

from perdura.abi.context import ContextLifecycle
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.memory_queries import ContextMemoryRead
from perdura.infra.persistence.context.layout import ContextDirectories
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.execution.memory_runtimes import MemoryRuntimes
from perdura.primitive.identities import ContextId


class LocalContextMemoryReads:
    def __init__(
        self,
        reads: LocalOperatorContextReads,
        *,
        configurations: ContextRuntimeQueries,
        memory: MemoryRuntimes,
        directories: ContextDirectories,
    ) -> None:
        self._reads = reads
        self._configurations = configurations
        self._memory = memory
        self._directories = directories

    async def read(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextMemoryRead:
        if call.principal_id is None:
            raise PermissionError(
                "Memory observation requires an authenticated operator"
            )
        state = await self._reads.now(call, context_id)
        configuration = await self._configurations.configuration_for(state)
        if state.record.lifecycle is not ContextLifecycle.OPEN:
            return ContextMemoryRead(runtime=None, memory_root=None)
        # A Context at rest since the Host started has not opened its memory yet.
        await self._memory.ensure(configuration)
        root = self._directories.memory_relative(context_id)
        return ContextMemoryRead(
            runtime=self._memory.operator_runtime_for(configuration, call.principal_id),
            memory_root=root,
        )
