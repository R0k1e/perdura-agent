"""Address a Context through its canonical Channel and owning command writer."""

from collections.abc import Awaitable, Callable
from functools import partial
from typing import Protocol

from perdura.abi.execution.context_operations import (
    ContextCaller,
)
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import (
    ChannelSendIntent,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.reclaimed_workspace_reopening import (
    ReclaimedWorkspaceSender,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.work_result_files import (
    AgentSubmissionFiles,
    SubmissionFile,
    delivered_file,
    delivered_version,
    named_files,
    staged_files,
)
from perdura.kernel.communication.channel_rows import (
    channel_members,
    channel_owner,
    channel_row,
    is_member,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    new_post,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.context.flag_rows import code_call_flags
from perdura.kernel.context.rows import MESSAGE, OPERATION
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.messaging.rows import RowReader
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter

_FILES = TypeAdapter(tuple[str, ...])


class ReferencedChannelTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    owner_context_id: ContextId
    sender_endpoint_id: EndpointId
    endpoints: tuple[CommunicationEndpoint, ...]


class ContextChannelSender(Protocol):
    async def result_attachment(
        self, caller: ContextCaller, version_id: MessageId
    ) -> ResourceAttachment: ...

    def workspace_sender(
        self, caller: ContextCaller
    ) -> ReclaimedWorkspaceSender | None: ...

    async def inspect_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
    ) -> ReferencedChannelTarget: ...

    async def send_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
        publications: AgentSubmissionFiles | None = None,
    ) -> JsonObject | None: ...


def _members_for(
    rows: RowReader,
    channel_id: ChannelId,
    sender: EndpointId,
    *,
    reply_to: MessageId | None = None,
) -> tuple[CommunicationEndpoint, ...]:
    """Who is in a Channel, for a sender that is one of them."""

    channel_row(rows, channel_id)
    if reply_to is not None:
        anchor = rows.get(MESSAGE, str(reply_to))
        if anchor is None or anchor.channel_id != channel_id:
            raise PermissionError("A reply must answer a message of the same Channel")
    if not is_member(rows, channel_id, sender):
        raise PermissionError("Context sender is not a member of the Channel")
    return channel_members(rows, channel_id)


def _flags_of_call(rows: RowReader, operation_id: OperationId) -> RequestFlags:
    operation = rows.get(OPERATION, str(operation_id))
    if operation is None:
        raise LookupError(f"The sending call is absent: {operation_id}")
    return code_call_flags(rows, operation.operation_id)[0]


class ContextAgentMessages:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        resources: Callable[[ContextId], ResourceApplicationService],
        clock: Callable[[], OccurredAt],
        hand_over: Callable[[ContextId, ContextId], Awaitable[None]],
        senders: Callable[[ContextCaller], ReclaimedWorkspaceSender] | None = None,
    ) -> None:
        self._senders = senders
        # Gives one Context its copies of what another one's Channels hold.
        self._hand_over = hand_over
        self._access = access
        self._coordinator = coordinator
        self._resources = resources
        self._clock = clock

    async def result_attachment(
        self, caller: ContextCaller, version_id: MessageId
    ) -> ResourceAttachment:
        return await self._access.result_attachment(caller, version_id)

    def workspace_sender(
        self, caller: ContextCaller
    ) -> ReclaimedWorkspaceSender | None:
        """The caller's authority in the one delivery entry to a workspace."""

        return None if self._senders is None else self._senders(caller)

    async def inspect_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
    ) -> ReferencedChannelTarget:
        async with self._coordinator.held():
            return await self._inspect_channel_held(
                caller, intent, expected_owner=expected_owner
            )

    async def _inspect_channel_held(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
    ) -> ReferencedChannelTarget:
        await self._access.validate_channel_send_preparation(caller, intent)
        owner = await self._access.read(
            caller.context_id, lambda rows: channel_owner(rows, intent.channel_id)
        )
        if owner != expected_owner:
            raise ValueError("Referenced Channel changed its canonical owner")
        await self._access.preparation_target(
            caller, expected_owner, FileAccess.READ_WRITE
        )
        sender = context_endpoint_id(caller.context_id)
        return ReferencedChannelTarget(
            owner_context_id=expected_owner,
            sender_endpoint_id=sender,
            endpoints=await self._access.read(
                expected_owner,
                lambda rows: _members_for(
                    rows,
                    intent.channel_id,
                    sender,
                    reply_to=MessageId(intent.reply_to_message_id)
                    if intent.reply_to_message_id
                    else None,
                ),
            ),
        )

    async def send_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
        publications: AgentSubmissionFiles | None = None,
    ) -> JsonObject | None:
        async with self._coordinator.held():
            return await self._send_channel_held(
                caller,
                intent,
                expected_owner=expected_owner,
                delivery_targets=delivery_targets,
                expected_members=expected_members,
                publications=publications,
            )

    async def _send_channel_held(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
        publications: AgentSubmissionFiles | None = None,
    ) -> JsonObject | None:
        await self._access.validate_channel_send(caller, intent)
        owner = await self._access.read(
            caller.context_id, lambda rows: channel_owner(rows, intent.channel_id)
        )
        if owner == caller.context_id:
            return None
        if owner != expected_owner:
            raise ValueError("Referenced Channel changed its canonical owner")
        return await self._send_held(
            caller,
            context_id=owner,
            channel_id=intent.channel_id,
            content=TextMessageContent(
                kind=MessageContentKind.TEXT, text=str(intent.text)
            ),
            files=tuple(dict.fromkeys(intent.files)),
            reply_to=MessageId(intent.reply_to_message_id)
            if intent.reply_to_message_id
            else None,
            delivery_targets=delivery_targets,
            expected_members=expected_members,
            publications=publications,
            alert=intent.alert,
        )

    async def _attached_held(
        self,
        caller: ContextCaller,
        publications: AgentSubmissionFiles | None,
        path: str,
    ) -> SubmissionFile:
        version = delivered_version(path)
        if version is not None:
            return await delivered_file(
                self._resources(caller.context_id),
                await self.result_attachment(caller, version),
            )
        if publications is None:
            raise PermissionError(
                "Only a call of code attaches the files its process holds"
            )
        return await publications.read_held(caller, path)

    async def _send_held(
        self,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        channel_id: ChannelId,
        content: TextMessageContent,
        files: tuple[str, ...],
        reply_to: MessageId | None,
        delivery_targets: tuple[DirectDeliveryTarget, ...] = (),
        expected_members: tuple[EndpointId, ...] | None = None,
        publications: AgentSubmissionFiles | None = None,
        alert: bool = False,
    ) -> JsonObject:
        """Post one message into another Context.

        ``publications`` reads the files a call of code attaches, from the
        files its own process holds.
        """
        command_id = CommandId(
            derive_intent_digest(
                "context.send", caller.model_dump_json(), str(context_id)
            )
        )
        message_id = derive_message_id(command_id, 0)
        await self._access.target(caller, context_id, FileAccess.READ_WRITE)
        sender = context_endpoint_id(caller.context_id)
        members = await self._access.read(
            context_id, lambda rows: _members_for(rows, channel_id, sender)
        )
        if (
            expected_members is not None
            and tuple(sorted(member.endpoint_id for member in members))
            != expected_members
        ):
            raise PermissionError(
                "Channel membership changed after Context send preparation"
            )
        receipt: JsonObject = {
            "message_id": str(message_id),
            "channel_id": str(channel_id),
        }
        if (
            await self._access.read_target_command_receipt(
                caller, context_id, command_id
            )
            is not None
        ):
            await self._hand_over(context_id, caller.context_id)
            return receipt
        flags = await self._access.read(
            caller.context_id, lambda rows: _flags_of_call(rows, caller.operation_id)
        )
        occurred_at = self._clock()
        attachments: tuple[ResourceAttachment, ...] = ()
        if files:
            attachments = await staged_files(
                await named_files(
                    files, partial(self._attached_held, caller, publications)
                ),
                self._resources(context_id),
                lambda place, _identity: derive_intent_digest(
                    "context.send.file", str(command_id), str(place)
                ),
                occurred_at,
            )
        await self._access.submit_target(
            caller,
            context_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=new_post(
                    message_id,
                    channel_id=channel_id,
                    sender=sender,
                    says=content,
                    at=occurred_at,
                    reply_to=reply_to,
                    attachments=attachments,
                    alert=alert,
                    request_flags=flags,
                    delivery_targets=delivery_targets,
                    expected_members=expected_members,
                ),
            ),
        )
        await self._hand_over(context_id, caller.context_id)
        return receipt
