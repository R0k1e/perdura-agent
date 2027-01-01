"""Read activity from the authenticated operator's exact owning Context log."""

from collections.abc import Callable

from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.message_log import MessageLogCapabilityUnavailable
from perdura.primitive.identities import ContextId


class LocalContextActivityReads:
    def __init__(
        self,
        *,
        contexts: ContextSupervisor,
        coordinator: ContextAdmissionCoordinator,
        reads: LocalOperatorContextReads,
    ) -> None:
        self._contexts = contexts
        self._coordinator = coordinator
        self._reads = reads

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        return await self._reads.directory(call)

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        return await self._reads.stored_title(call, context_id)

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        LocalOperatorContextReads.authorize_operator_call(call)
        await self._coordinator.settled()
        # The rows of a Context whose owner failed would still answer.
        self._contexts.require_available(context_id)
        try:
            return await self._contexts.read(context_id, question)
        except MessageLogCapabilityUnavailable as error:
            raise ContextRuntimeUnavailableError(context_id) from error
