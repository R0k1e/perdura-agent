"""The reads the settings page has on held Contexts; nothing is written."""

from collections.abc import Callable

from perdura.app.application_boundary import (
    BoundaryCallContext,
    authorize_operator_call,
)
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.resolution import (
    ContextLineage,
    ResolvedContext,
    resolve_context,
)
from perdura.kernel.instance.context_provisioning import ContextDirectory
from perdura.primitive.identities import ContextId, InferenceAddress

from helpers.held_contexts import HeldContext, HeldContexts
from helpers.plugin_removal import context_directory


class SettingsRows:
    """The reads the settings page has on these Contexts; nothing is written."""

    def __init__(
        self,
        *contexts: HeldContext,
        pending: tuple[PostedCommunicationMessage, ...] = (),
    ) -> None:
        self._pending = pending
        self._contexts = HeldContexts(contexts)
        self._directory = context_directory(tuple(item.context_id for item in contexts))
        self.hold = ContextAdmissionCoordinator().hold

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        authorize_operator_call(call)
        return await self._contexts.read(context_id, question)

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        authorize_operator_call(call)
        return self._contexts.now_at_once(context_id).record.title

    async def pending_requests(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> tuple[PostedCommunicationMessage, ...]:
        del call, context_id
        return self._pending

    async def snapshot_directory(self, call: BoundaryCallContext) -> ContextDirectory:
        authorize_operator_call(call)
        return self._directory

    async def lineage_for_held(self, state: ContextNow) -> ContextLineage:
        nodes = [state.record]
        while (parent := nodes[0].parent_context_id) is not None:
            nodes.insert(0, self._contexts.now_at_once(parent).record)
        return ContextLineage(nodes=tuple(nodes))

    async def read_configuration(
        self, state: ContextNow, run_id: InferenceAddress | None = None
    ) -> ResolvedContext:
        del run_id
        return resolve_context(await self.lineage_for_held(state))

    async def read_configuration_held(
        self, state: ContextNow, run_id: InferenceAddress | None = None
    ) -> ResolvedContext:
        return await self.read_configuration(state, run_id)
