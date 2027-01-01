"""Bind only a provider-proven conversation of an authorized setup person."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.endpoint import EndpointKind, context_endpoint_id
from perdura.app.im_session_attachment import attach_im_session
from perdura.kernel.communication.messages import PreparedAccountDeliveryBinding
from perdura.kernel.communication.models import ImEndpointDescriptor
from perdura.kernel.context.reads import ContextReads, ContextRows
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.outbound_rows import AwaitedPerson
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    OccurredAt,
    OperationId,
)


class SetupConversationRuntime(ContextReads, Protocol):
    def new_deadline(self) -> LocalDeadline: ...
    def command_time(self) -> OccurredAt: ...
    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt: ...


@dataclass(frozen=True)
class SetupConversationAttachment:
    runtime: SetupConversationRuntime
    context_id: ContextId
    operation_id: OperationId
    conversation_id: str

    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.runtime.read(self.context_id, question)

    def command_id(self, operation: str) -> CommandId:
        return CommandId(
            f"im-activation:{self.operation_id}:{self.conversation_id}:{operation}"
        )

    def clock(self) -> OccurredAt:
        return self.runtime.command_time()

    async def submit(self, command: Command) -> None:
        await self.runtime.submit(
            self.context_id, command, deadline=self.runtime.new_deadline()
        )


async def bind_setup_conversation(
    runtime: SetupConversationRuntime,
    context_id: ContextId,
    awaited: AwaitedPerson,
    conversation_id: str,
) -> ChannelId:
    """The send receipt or exact incoming sender establishes this association."""
    target = awaited.target
    if not target.setup_person or not isinstance(
        target.binding, PreparedAccountDeliveryBinding
    ):
        raise ValueError("Setup binding requires its exact prepared account and person")
    return await attach_im_session(
        SetupConversationAttachment(
            runtime, context_id, awaited.operation_id, conversation_id
        ),
        descriptor=ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=target.provider,
            connection=target.binding.account.profile_name,
            session=conversation_id,
            name=target.binding.account.profile_name,
            owner_context_id=context_id,
            profile_id=target.profile_id,
            profile_owner=target.profile_owner,
            setup_person=target.setup_person,
            setup_account=target.binding.account,
        ),
        member_endpoint_id=context_endpoint_id(context_id),
    )
