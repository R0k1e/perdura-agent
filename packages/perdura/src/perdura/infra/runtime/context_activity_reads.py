"""Read activity from the authenticated operator's exact owning Context log."""

from collections.abc import Callable

from perdura.abi.notice.message_name import MessageName
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.infra.runtime.context_reads import LocalOperatorContextReads
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.kernel.messaging.message_log import (
    MessageLogCapabilityUnavailable,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
)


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
        async with self._coordinator.hold():
            return await self._contexts.read(context_id, question)

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        LocalOperatorContextReads.authorize_operator_call(call)
        async with self._coordinator.hold():
            return await self._contexts.get_message(context_id, message_id)

    async def named_time_page(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        *,
        name: MessageName,
        high_water: LogPosition,
        before: tuple[OccurredAt, LogPosition] | None,
        not_before: OccurredAt | None,
        limit: int,
    ) -> tuple[PositionedMessage, ...]:
        LocalOperatorContextReads.authorize_operator_call(call)
        time_key = (
            None
            if before is None
            else MessageTimeKey(occurred_at=before[0], sequence=before[1])
        )
        async with self._coordinator.hold():
            try:
                page = await self._contexts.read_named_before_time(
                    context_id,
                    name,
                    high_water=high_water,
                    before=time_key,
                    limit=limit,
                    not_before=not_before,
                )
            except MessageLogCapabilityUnavailable as error:
                raise ContextRuntimeUnavailableError(context_id) from error
        return page
