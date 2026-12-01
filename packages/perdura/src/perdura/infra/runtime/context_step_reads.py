"""Recorded Step reads bind exact owner logs and frozen Plugin Handle contracts."""

from collections.abc import Awaitable, Callable, Mapping

from perdura.abi.notice.message import Message
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.handle_contract_port import HandleContractReadPort
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.handle_contracts import DeclaredHandleContracts
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import ContextId, MessageId


class LocalContextStepReads:
    def __init__(
        self,
        reads: LocalOperatorContextReads,
        *,
        contexts: ContextSupervisor,
        configurations: ContextRuntimeQueries,
        memory_root: Callable[[RunRecord], Awaitable[str | None]],
    ) -> None:
        self._reads = reads
        self._contexts = contexts
        self._configurations = configurations
        self._memory_root = memory_root

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        return await self._reads.snapshot(call, context_id)

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message:
        return await self._reads.message(call, context_id, message_id)

    async def messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_ids: tuple[MessageId, ...],
    ) -> Mapping[MessageId, PositionedMessage]:
        self._reads.authorize_operator_call(call)
        return await self._contexts.get_messages(context_id, message_ids)

    async def handle_contracts(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> HandleContractReadPort:
        state = await self._reads.snapshot(call, run.invocation.context_id)
        actual = state.run(run.invocation.run_id)
        if actual.configuration != run.configuration:
            raise ValueError("Step inspection requires its frozen Run configuration")
        configuration = await self._configurations.configuration_for(
            state, run.invocation.run_id
        )
        view = self._configurations.runtime_for(configuration)
        return DeclaredHandleContracts(view.registry.handle_classes)

    async def memory_root(
        self, call: BoundaryCallContext, run: RunRecord
    ) -> str | None:
        await self._reads.snapshot(call, run.invocation.context_id)
        return await self._memory_root(run)
