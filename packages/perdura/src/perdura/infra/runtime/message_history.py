"""Read the original Instance and Context SQLite logs under operator authority."""

from perdura.abi.notice.message_history import MessageHistoryPage
from perdura.app.application_boundary import BoundaryCallContext
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.infra.runtime.instance_lifecycle import InstanceLifecycle
from perdura.primitive.identities import ContextId, LogPosition


class LocalMessageHistoryReads:
    def __init__(
        self, *, instance: InstanceLifecycle, contexts: ContextSupervisor
    ) -> None:
        self._instance = instance
        self._contexts = contexts

    async def instance(
        self, call: BoundaryCallContext, *, after: LogPosition, limit: int
    ) -> MessageHistoryPage:
        LocalOperatorContextReads.authorize_operator_call(call)
        return await self._instance.read_instance_history(after=after, limit=limit)

    async def context(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageHistoryPage:
        LocalOperatorContextReads.authorize_operator_call(call)
        return await self._contexts.read_history(context_id, after=after, limit=limit)
