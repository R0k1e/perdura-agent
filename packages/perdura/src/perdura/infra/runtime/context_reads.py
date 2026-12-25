"""Operator reads through the actual Instance directory, Context owners, and CAS."""

from collections.abc import Callable, Mapping
from functools import partial

import anyio
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.app.application_boundary import (
    BoundaryCallContext,
    authorize_operator_call,
)
from perdura.app.context_actor_access import (
    ContextLineageNotOpen,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_applications import (
    PluginPortBindingDirectory,
    project_context_applications,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.contracts.dashboard.contexts import (
    DashboardContextApplicationView,
    DashboardWorkspaceFolderView,
)
from perdura.infra.runtime.context_provisioning import InstanceContextControl
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.pending_requests import answerable, open_requests
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.now import ContextNow
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import OPERATION
from perdura.kernel.context.work.terminal import WorkTerminal
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.message_log import (
    CommandCommitReceipt,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.resource.context_rows import registered_resource
from perdura.kernel.resource.models import ResourceRecord
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    WorkItemId,
)

# How long a read waits on an opening before giving the owner's ordinary refusal.
_OPENING_READ_WAIT_SECONDS = 10.0


class LocalOperatorContextReads:
    def __init__(
        self,
        *,
        instance: InstanceContextControl,
        contexts: ContextSupervisor,
        configurations: ContextRuntimeQueries,
        bindings: PluginPortBindingDirectory,
    ) -> None:
        self._instance = instance
        self._contexts = contexts
        self._configurations = configurations
        self._bindings = bindings

    @staticmethod
    def authorize_operator_call(call: BoundaryCallContext) -> None:
        authorize_operator_call(call)

    async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
        self.authorize_operator_call(call)
        if self._instance.control_plane_fault is not None:
            raise ActorFaultedError(
                "Instance Context directory is unavailable"
            ) from self._instance.control_plane_fault
        return self._instance.state.contexts

    async def workspace_folder(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> DashboardWorkspaceFolderView | None:
        self.authorize_operator_call(call)
        folder = self._contexts.directories.shared_workspace_folder(context_id)
        return (
            None
            if folder is None
            else DashboardWorkspaceFolderView(
                path=str(folder), git_repository=(folder / ".git").exists()
            )
        )

    async def stored_title(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> str | None:
        self.authorize_operator_call(call)
        try:
            state = await self._contexts.now(context_id)
        except ContextRuntimeUnavailableError:
            # The stored rows are unreadable too; nothing names it.
            return None
        return state.record.title

    async def command_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        await self.snapshot(call, context_id)
        return await self._contexts.read_command_receipt(context_id, command_id)

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        self.authorize_operator_call(call)
        await self._require_served(context_id)
        return await self._contexts.now(context_id)

    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextNow:
        self.authorize_operator_call(call)
        await self._require_served(context_id)
        return await self._contexts.now(context_id)

    async def read[AnswerT](
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        question: Callable[[ContextRows], AnswerT],
    ) -> AnswerT:
        self.authorize_operator_call(call)
        await self._require_served(context_id)
        return await self._contexts.read(context_id, question)

    async def messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        message_ids: tuple[MessageId, ...],
    ) -> Mapping[MessageId, PositionedMessage]:
        self.authorize_operator_call(call)
        return await self._contexts.get_messages(context_id, message_ids)

    async def named_messages(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        name: MessageName,
        *,
        high_water: LogPosition,
        before: MessageTimeKey | None = None,
        not_before: OccurredAt | None = None,
        limit: int,
    ) -> tuple[PositionedMessage, ...]:
        self.authorize_operator_call(call)
        return await self._contexts.read_named_before_time(
            context_id,
            name,
            high_water=high_water,
            before=before,
            limit=limit,
            not_before=not_before,
        )

    async def read_operation(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        operation_id: OperationId,
    ) -> NativeOperationRecord | None:
        self.authorize_operator_call(call)
        await self._require_served(context_id)
        return await self._contexts.read(
            context_id, lambda rows: rows.get(OPERATION, operation_id)
        )

    async def receipt_positions(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        through: LogPosition,
        identities: tuple[MessageId, ...],
    ) -> tuple[int, dict[MessageId, int]]:
        """Where the Context last changed what it declares, and each fact named."""

        changed = await self.named_messages(
            call, context_id, CONTEXT_METADATA_CHANGED, high_water=through, limit=1
        )
        return max((position for position, _, _ in changed), default=0), (
            await self._contexts.receipt_message_positions(
                context_id, through, identities
            )
        )

    async def work_ends(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        work_item_id: WorkItemId,
        through: LogPosition,
    ) -> tuple[WorkTerminal, ...]:
        """Every time a WorkItem ended, the first first."""

        self.authorize_operator_call(call)
        ends: list[WorkTerminal] = []
        after = LogPosition(0)
        while (
            end := await self._contexts.first_work_terminal_after(
                context_id, work_item_id, after=after, through=through
            )
        ) is not None:
            ends.append(end)
            after = end.position
        return tuple(ends)

    async def _require_served(self, context_id: ContextId) -> None:
        """Refuse, with the cause, a Context that cannot serve.

        Its rows would answer also when its owner failed, and a page made from
        them would look like that of an Agent that works. A directory intent is
        opened inside one admission hold: a read that meets one waits for that
        hold first.
        """
        entry = self._instance.state.contexts.entry(context_id)
        if entry is None or entry.phase is ContextProvisioningPhase.DELETING:
            # The read itself says that it is gone.
            return
        if entry.phase is ContextProvisioningPhase.INTENT:
            with anyio.move_on_after(_OPENING_READ_WAIT_SECONDS):
                await self._configurations.admission_settled()
        self._contexts.require_available(context_id)

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message:
        await self.snapshot(call, context_id)
        return await self._contexts.message(context_id, message_id)

    async def resource(
        self, call: BoundaryCallContext, context_id: ContextId, resource_id: ResourceId
    ) -> ResourceRecord:
        return await self.read(
            call, context_id, partial(registered_resource, resource_id=resource_id)
        )

    async def applications(
        self,
        call: BoundaryCallContext,
        state: ContextNow,
        inference_id: InferenceAddress | None = None,
        *,
        owned_only: bool = False,
    ) -> tuple[DashboardContextApplicationView, ...]:
        self.authorize_operator_call(call)
        try:
            # A port call of a closed Context, or of one under a closed
            # ancestor, is refused; its apps say so with the same refusal.
            await self._configurations.require_context_access(state.record.context_id)
            unavailable_reason = None
        except ContextLineageNotOpen as refusal:
            unavailable_reason = str(refusal)
        # Closure can release materialized views while a read awaits, so the
        # view is built immediately before the synchronous projection.
        configuration = await self._configurations.configuration_for(
            state, inference_id
        )
        return project_context_applications(
            self._configurations.runtime_for(configuration).registry,
            bindings=self._bindings,
            context_id=state.record.context_id,
            configuration=configuration,
            inference_id=inference_id,
            owned_only=owned_only,
            unavailable_reason=unavailable_reason,
        )

    async def pending_requests(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> tuple[PostedCommunicationMessage, ...]:
        """The cards shown in this Context that an answer still reaches."""

        cards = await self.read(call, context_id, open_requests)
        asked_for: dict[ContextId, list[PostedCommunicationMessage]] = {}
        for card in cards:
            if not isinstance(content := card.content, InteractionRequestContent):
                raise ValueError("Pending request classification returned non-request")
            asked_for.setdefault(content.context_id, []).append(card)
        # A card shown here may ask for another Context, whose rows judge it.
        reached: set[MessageId] = set()
        for owner, theirs in asked_for.items():
            reached |= await self.read(
                call, owner, partial(answerable, cards=tuple(theirs))
            )
        return tuple(card for card in cards if card.message_id in reached)
