"""Operator reads through the actual Instance directory, Context owners, and CAS."""

from collections.abc import Mapping
from functools import partial

import anyio
from anyio import to_thread
from perdura.abi.context import ContextLifecycle
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.app.application_boundary import (
    BoundaryCallContext,
    authorize_operator_call,
)
from perdura.app.channel_use_cases import reader_endpoints
from perdura.app.context_actor_access import (
    ContextLineageNotOpen,
    ContextRuntimeUnavailableError,
)
from perdura.app.context_applications import (
    PluginPortBindingDirectory,
    project_context_applications,
)
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.app.receipt_buckets import ReceiptBuckets
from perdura.app.receipt_work_history import ReceiptWorkHistory
from perdura.app.stored_message_views import stored_attention_facts
from perdura.contracts.dashboard.contexts import (
    DashboardContextApplicationView,
    DashboardWorkspaceFolderView,
)
from perdura.infra.runtime.context_provisioning import InstanceContextControl
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.actor.ref import ActorFaultedError
from perdura.kernel.communication.attention_queries import (
    pending_requests_for_reader,
    stored_pending_requests,
)
from perdura.kernel.communication.interaction_commands import approval_still_applies
from perdura.kernel.communication.models import (
    InteractionRequestContent,
    PostedCommunicationMessage,
)
from perdura.kernel.communication.stored_messages import StoredMessageReads
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningPhase,
)
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.legacy.steps import StepProjectionFacts
from perdura.kernel.messaging.message_log import (
    CommandCommitReceipt,
    MessageLogError,
    MessageTimeKey,
    PositionedMessage,
)
from perdura.kernel.operation.records import NativeOperationRecord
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
    StepId,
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
            state = await self._contexts.read_stored_state(context_id)
        except (MessageLogError, ValueError, ContextRuntimeUnavailableError):
            # The stored current record is unreadable too; nothing names it.
            return None
        return state.record.title

    async def command_receipt(
        self, call: BoundaryCallContext, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        await self.snapshot(call, context_id)
        return await self._contexts.read_command_receipt(context_id, command_id)

    async def snapshot(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        self.authorize_operator_call(call)
        await self._opening_settled(context_id)
        return await self._contexts.snapshot(context_id)

    async def current(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> ContextState:
        self.authorize_operator_call(call)
        await self._opening_settled(context_id)
        return await self._contexts.current(context_id)

    async def read_replay_step(
        self, call: BoundaryCallContext, context_id: ContextId, step_id: StepId
    ) -> StepProjectionFacts:
        self.authorize_operator_call(call)
        await self._opening_settled(context_id)
        return await self._contexts.read_replay_step(context_id, step_id)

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
        before: MessageTimeKey | None,
        not_before: OccurredAt | None,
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
        await self._opening_settled(context_id)
        try:
            return await self._contexts.read_current_operation(context_id, operation_id)
        except LookupError:
            return None

    async def read_receipt_work(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptWorkHistory | None:
        self.authorize_operator_call(call)
        return await self._contexts.read_receipt_work(
            state.record.context_id, state.log_position
        )

    async def read_receipt_buckets(
        self, call: BoundaryCallContext, state: ContextState
    ) -> ReceiptBuckets | None:
        self.authorize_operator_call(call)
        return await self._contexts.read_receipt_buckets(
            state.record.context_id, state.log_position
        )

    async def receipt_message_positions(
        self,
        call: BoundaryCallContext,
        state: ContextState,
        identities: tuple[MessageId, ...],
    ) -> dict[MessageId, int]:
        self.authorize_operator_call(call)
        return await self._contexts.receipt_message_positions(
            state.record.context_id, state.log_position, identities
        )

    async def _opening_settled(self, context_id: ContextId) -> None:
        """A directory intent is opened inside one admission hold.

        A read that meets one waits for that hold and then asks the owner, which
        still refuses an intent nobody is opening or an owner that failed.
        """
        entry = self._instance.state.contexts.entry(context_id)
        if entry is None or entry.phase is not ContextProvisioningPhase.INTENT:
            return
        with anyio.move_on_after(_OPENING_READ_WAIT_SECONDS):
            await self._configurations.admission_settled()

    async def message(
        self, call: BoundaryCallContext, context_id: ContextId, message_id: MessageId
    ) -> Message:
        await self.snapshot(call, context_id)
        return await self._contexts.message(context_id, message_id)

    async def resource(
        self, call: BoundaryCallContext, context_id: ContextId, resource_id: ResourceId
    ) -> ResourceRecord:
        state = await self.snapshot(call, context_id)
        return state.resources.require(resource_id)

    async def applications(
        self,
        call: BoundaryCallContext,
        state: ContextState,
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

    async def stored_messages(
        self, call: BoundaryCallContext, state: ContextState
    ) -> StoredMessageReads:
        """Paged reads of the Messages `state` knows, for one it holds only some of."""
        self.authorize_operator_call(call)
        return await self._contexts.stored_messages(
            state.record.context_id, through=state.communication.message_count
        )

    async def pending_requests(
        self, call: BoundaryCallContext, state: ContextState
    ) -> tuple[PostedCommunicationMessage, ...]:
        self.authorize_operator_call(call)
        readers = reader_endpoints(state)
        if not readers:
            return ()
        # Only canonical requests visible to these registered endpoints need an
        # owner lookup. Classification of membership and replies remains shared;
        # a current view asks the store for the requests nobody answered.
        if state.communication.is_complete:
            candidates = await to_thread.run_sync(
                partial(
                    pending_requests_for_reader,
                    state.communication,
                    readers,
                    unanswerable_runs=frozenset(),
                )
            )
        else:
            candidates = stored_pending_requests(
                await stored_attention_facts(
                    await self.stored_messages(call, state), state, readers
                )
            )
        owners: dict[ContextId, ContextState] = {state.record.context_id: state}
        pending: list[PostedCommunicationMessage] = []
        for message in candidates:
            content = message.content
            if not isinstance(content, InteractionRequestContent):
                raise ValueError("Pending request classification returned non-request")
            owner = owners.get(content.context_id)
            if owner is None:
                owner = await self.snapshot(call, content.context_id)
                owners[content.context_id] = owner
            if content.run_id is not None:
                run_by_id(owner, content.run_id)
            if (
                owner.record.lifecycle is ContextLifecycle.OPEN
                and approval_still_applies(owner, content, message.message_id)
            ):
                pending.append(message)
        return tuple(pending)
