"""Bind only a provider-proven conversation of an authorized setup person."""

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.app.im_session_attachment import attach_im_session
from perdura.kernel.communication.messages import (
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.communication.reducer import CommunicationState
from perdura.kernel.context.state import ContextState
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.primitive.identities import ChannelId, CommandId, ContextId, OccurredAt


class SetupConversationRuntime(Protocol):
    async def snapshot(self, context_id: ContextId) -> ContextState: ...
    def new_deadline(self) -> LocalDeadline: ...
    def command_time(self) -> OccurredAt: ...
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


@dataclass(frozen=True)
class SetupConversationAttachment:
    runtime: SetupConversationRuntime
    context_id: ContextId
    operation: OperationRecord
    conversation_id: str

    async def communication(self) -> CommunicationState:
        return (await self.runtime.snapshot(self.context_id)).communication

    def command_id(self, operation: str) -> CommandId:
        return CommandId(
            f"im-activation:{self.operation.operation_id}:{self.conversation_id}:{operation}"
        )

    def clock(self) -> OccurredAt:
        return self.runtime.command_time()

    async def submit(self, command: Command) -> None:
        await self.runtime.submit(
            self.context_id, command, deadline=self.runtime.new_deadline()
        )


async def bind_setup_conversation(
    runtime: SetupConversationRuntime,
    state: ContextState,
    operation: OperationRecord,
    target: ImDeliveryTarget,
    conversation_id: str,
) -> ChannelId:
    """The send receipt or exact incoming sender establishes this association."""
    if not target.setup_person or not isinstance(
        target.binding, PreparedAccountDeliveryBinding
    ):
        raise ValueError("Setup binding requires its exact prepared account and person")
    return await attach_im_session(
        SetupConversationAttachment(
            runtime, state.record.context_id, operation, conversation_id
        ),
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=target.provider,
            connection=target.binding.account.profile_name,
            session=conversation_id,
            name=target.binding.account.profile_name,
            owner_context_id=state.record.context_id,
            profile_id=target.profile_id,
            profile_owner=target.profile_owner,
            setup_person=target.setup_person,
            setup_account=target.binding.account,
        ),
        member_endpoint_id=(
            context_endpoint_id(state.record.context_id)
            if operation.run_id is None
            else run_by_id(state, operation.run_id).responsible_endpoint_id
        ),
    )
