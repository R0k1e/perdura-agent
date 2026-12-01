"""Bind minimal internal ports to the same Instance and Context actors."""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_name import MessageName
from perdura.app.context_actor_access import (
    ContextChangeSubscription,
    ContextLogAdvanceSubscription,
)
from perdura.app.context_command_admission import ContextCommandAdmission
from perdura.app.context_conversation_dispatch import ContextConversationDispatcher
from perdura.app.context_transport_preparation import ContextTransportPreparation
from perdura.app.plugin.catalog import PluginInstanceRuntime
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.infra.runtime.context_supervisor import ContextSupervisor
from perdura.kernel.actor.state import InstanceState
from perdura.kernel.context.change_coverage import (
    ContextChangeCursor,
    ContextReadSnapshot,
)
from perdura.kernel.context.filesystem import ContextFilesystemRoots
from perdura.kernel.context.state import ContextState
from perdura.kernel.instance.context_provisioning import ContextProvisioningPhase
from perdura.kernel.instance.webhooks import InstanceWebhookState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import (
    AppendReceipt,
    CommandCommitReceipt,
    MessageLogPage,
    PositionedMessage,
)
from perdura.primitive.identities import (
    CommandId,
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)


@dataclass(frozen=True)
class ContextHostRuntime:
    """Internal admitted work; public ingress retains its own full call authority."""

    instance: PluginInstanceRuntime
    contexts: ContextSupervisor
    resources: Callable[[ContextId], ResourceApplicationService]
    deadline: Callable[[], LocalDeadline]
    instance_root: Path
    commands: ContextCommandAdmission
    transports: ContextTransportPreparation
    conversations: ContextConversationDispatcher

    @property
    def state(self) -> InstanceState:
        return self.instance.state

    def command_time(self) -> OccurredAt:
        return self.instance.command_time()

    def new_deadline(self) -> LocalDeadline:
        return self.deadline()

    @property
    def webhook_state(self) -> InstanceWebhookState:
        return self.state.webhooks

    def filesystem_roots(
        self, context_id: ContextId, run_id: RunId | None
    ) -> ContextFilesystemRoots:
        return self.contexts.directories.roots(context_id)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        return await self.instance.submit_instance(command)

    async def read_instance_command_receipt(
        self, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self.instance.read_instance_command_receipt(command_id)

    async def read_instance_message(self, message_id: MessageId) -> Message | None:
        return await self.instance.read_instance_message(message_id)

    def instance_resource_service(self) -> ResourceApplicationService:
        return self.instance.instance_resource_service()

    def context_resource_service(
        self, context_id: ContextId
    ) -> ResourceApplicationService:
        return self.resources(context_id)

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(
            entry.intent.context_id
            for entry in self.state.contexts.entries
            if entry.phase is ContextProvisioningPhase.READY
        )

    async def context_snapshot(self, context_id: ContextId) -> ContextState:
        return await self.contexts.snapshot(context_id)

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return await self.contexts.snapshot(context_id)

    async def current(self, context_id: ContextId) -> ContextState:
        return await self.contexts.current(context_id)

    async def read_snapshot(
        self, context_id: ContextId, after: ContextChangeCursor | None
    ) -> ContextReadSnapshot:
        return await self.contexts.read_snapshot(context_id, after)

    def resident_state(self, context_id: ContextId) -> ContextState:
        return self.contexts.resident_state(context_id)

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        # Settlement of already-admitted work remains possible after admission closes.
        return await self.commands.submit(context_id, command, deadline=deadline)

    async def submit_if_operation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        return await self.commands.submit_if_operation_pending(
            context_id, operation_id, command, deadline=deadline
        )

    async def submit_im_discovery_if_activation_pending(
        self,
        context_id: ContextId,
        operation_id: OperationId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt | None:
        return await self.commands.submit_im_discovery_if_activation_pending(
            context_id, operation_id, command, deadline=deadline
        )

    def subscribe_activity(self) -> ContextLogAdvanceSubscription:
        return self.contexts.subscribe_activity()

    def subscribe_changes(self) -> ContextChangeSubscription:
        return self.contexts.subscribe_changes()

    def subscribe(self, context_id: ContextId) -> ContextLogAdvanceSubscription:
        return self.contexts.subscribe(context_id)

    async def get_message(
        self, context_id: ContextId, message_id: MessageId
    ) -> PositionedMessage | None:
        return await self.contexts.get_message(context_id, message_id)

    async def read_command_receipt(
        self, context_id: ContextId, command_id: CommandId
    ) -> CommandCommitReceipt | None:
        return await self.contexts.read_command_receipt(context_id, command_id)

    async def read_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        return await self.contexts.read_after(context_id, position, limit=limit)

    async def read_run_stream_after(
        self, context_id: ContextId, position: LogPosition, *, limit: int
    ) -> MessageLogPage:
        return await self.contexts.read_run_stream_after(
            context_id, position, limit=limit
        )

    async def read_by_name(
        self,
        context_id: ContextId,
        name: MessageName,
        *,
        after: LogPosition,
        limit: int,
    ) -> MessageLogPage:
        return await self.contexts.read_by_name(
            context_id, name, after=after, limit=limit
        )
