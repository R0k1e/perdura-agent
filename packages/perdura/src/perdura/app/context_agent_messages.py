"""Address a Context through its canonical Channel and owning command writer."""

from collections.abc import Awaitable, Callable
from typing import Protocol

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.context_operations import (
    ContextCaller,
    ContextHostOperation,
    ContextSendRequest,
    context_caller,
)
from perdura.abi.execution.sandbox_policy import RequestFlags
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import (
    ChannelSendIntent,
    CommunicationOrigin,
)
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.permission import PermissionLevel, PermissionRequirement
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.availability import AgentRole
from perdura.app.context_admission import ContextAdmissionCoordinator
from perdura.app.context_execution_port import ContextExecutionAccess
from perdura.app.prepared_communication_targets import (
    StepChannelTargetAuthority,
    channel_target_requirements,
)
from perdura.app.reclaimed_workspace_reopening import (
    ReclaimedWorkspaceSender,
    deliver_to_workspace,
)
from perdura.app.resource_use_cases import ResourceApplicationService
from perdura.app.work_result_files import AgentSubmissionFiles
from perdura.kernel.communication.context_opening import parent_context_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import message_by_id
from perdura.kernel.context.operation_source import caller_endpoint, calling_code
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_intent_digest, derive_message_id
from perdura.kernel.run.runtime_projection import run_flags
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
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
        source_files: AgentSubmissionFiles,
        native_request_flags: RequestFlags | None,
    ) -> JsonObject | None: ...


class PreparedContextSend(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    caller: ContextCaller
    request: ContextSendRequest
    sender_endpoint_id: EndpointId
    delivery_targets: tuple[DirectDeliveryTarget, ...]
    expected_members: tuple[EndpointId, ...]


class ContextAgentMessages:
    def __init__(
        self,
        *,
        access: ContextExecutionAccess,
        coordinator: ContextAdmissionCoordinator,
        files: AgentSubmissionFiles,
        resources: Callable[[ContextId], ResourceApplicationService],
        clock: Callable[[], OccurredAt],
        senders: Callable[[ContextCaller], ReclaimedWorkspaceSender] | None = None,
    ) -> None:
        self._senders = senders
        self._access = access
        self._coordinator = coordinator
        self._files = files
        self._resources = resources
        self._clock = clock

    async def result_attachment(
        self, caller: ContextCaller, version_id: MessageId
    ) -> ResourceAttachment:
        return await self._access.result_attachment(caller, version_id)

    async def prepare_send(
        self,
        caller: ContextCaller,
        request: ContextSendRequest,
        ctx: StepKernelCtx,
        *,
        requirements: tuple[PermissionRequirement, ...],
        ownership: tuple[PermissionRequirement, ...],
    ) -> PreparedEffectPort:
        async def admit() -> tuple[ContextState, ContextId]:
            source = await self._access.validate_preparation(
                caller,
                ContextHostOperation.SEND,
                {
                    "context_id": request.context_id,
                    "message": request.message,
                    "files": list(request.files),
                },
            )
            return source, request.context_id

        async def read_target(
            source: ContextState, _restored: ContextState | None
        ) -> tuple[ChannelId, EndpointId, tuple[CommunicationEndpoint, ...]]:
            target = await self._access.preparation_target(
                caller, request.context_id, FileAccess.READ_WRITE
            )
            channel_id = parent_context_channel_id(
                request.context_id, caller.context_id
            )
            target.communication.channel(channel_id)
            sender = caller_endpoint(source, caller)
            if not target.communication.is_member(channel_id, sender):
                raise PermissionError(
                    "Context sender is not a member of the target Channel"
                )
            return (
                channel_id,
                sender,
                tuple(
                    target.communication.endpoint(member.endpoint_id).endpoint
                    for member in target.communication.memberships
                    if member.channel_id == channel_id
                ),
            )

        channel_id, sender, endpoints = await self.deliver_to_workspace(
            caller, admit, read_target
        )
        (
            channel_requirements,
            channel_ownership,
            targets,
            members,
        ) = await channel_target_requirements(
            StepChannelTargetAuthority(ctx),
            channel_owner=request.context_id,
            channel_id=channel_id,
            sender_endpoint_id=sender,
            endpoints=endpoints,
            level=PermissionLevel.READ_WRITE,
        )
        return PreparedEffect(
            provider_input=PreparedContextSend(
                caller=caller,
                request=request,
                sender_endpoint_id=sender,
                delivery_targets=targets,
                expected_members=members,
            ),
            _execute=self._execute_prepared_send,
            requirements=(*requirements, *channel_requirements),
            ownership=(*ownership, *channel_ownership),
        )

    async def _execute_prepared_send(
        self, prepared: PreparedContextSend, ctx: StepKernelCtx
    ) -> JsonObject:
        caller = context_caller(ctx)
        if caller != prepared.caller:
            raise PermissionError("Prepared Context send belongs to another caller")
        return await self.send(
            caller,
            context_id=prepared.request.context_id,
            message=prepared.request.message,
            files=prepared.request.files,
            delivery_targets=prepared.delivery_targets,
            expected_members=prepared.expected_members,
            expected_sender=prepared.sender_endpoint_id,
        )

    async def send(
        self,
        caller: ContextCaller,
        *,
        context_id: ContextId,
        message: str,
        files: tuple[str, ...],
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
        expected_sender: EndpointId,
    ) -> JsonObject:
        async def admit() -> tuple[ContextState, ContextId]:
            source = await self._access.validate_call(
                caller,
                ContextHostOperation.SEND,
                {"context_id": context_id, "message": message, "files": list(files)},
            )
            return source, context_id

        async def deliver(
            source: ContextState, _restored: ContextState | None
        ) -> JsonObject:
            return await self._send_held(
                caller,
                source,
                context_id=context_id,
                channel_id=parent_context_channel_id(context_id, caller.context_id),
                content=TextMessageContent(kind=MessageContentKind.TEXT, text=message),
                files=files,
                reply_to=None,
                delivery_targets=delivery_targets,
                expected_members=expected_members,
                expected_sender=expected_sender,
            )

        return await self.deliver_to_workspace(caller, admit, deliver)

    def workspace_sender(
        self, caller: ContextCaller
    ) -> ReclaimedWorkspaceSender | None:
        """The caller's authority in the one delivery entry to a workspace."""

        return None if self._senders is None else self._senders(caller)

    async def deliver_to_workspace[A, T](
        self,
        caller: ContextCaller,
        admit: Callable[[], Awaitable[tuple[A, ContextId | None]]],
        deliver: Callable[[A, ContextState | None], Awaitable[T]],
    ) -> T:
        return await deliver_to_workspace(
            self._coordinator.hold, self.workspace_sender(caller), admit, deliver
        )

    async def inspect_channel(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
    ) -> ReferencedChannelTarget:
        if self._coordinator.held_by_current_task():
            return await self._inspect_channel_held(
                caller, intent, expected_owner=expected_owner
            )
        async with self._coordinator.hold():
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
        self._coordinator.require_held()
        source = await self._access.validate_channel_send_preparation(caller, intent)
        owners = {
            item.source_context_id
            for item in source.conversation_inputs
            if item.channel_id == intent.channel_id
            and item.source_context_id != caller.context_id
        }
        if owners != {expected_owner}:
            raise ValueError("Referenced Channel changed its canonical owner")
        target = await self._access.preparation_target(
            caller, expected_owner, FileAccess.READ_WRITE
        )
        target.communication.channel(intent.channel_id)
        if intent.reply_to_message_id:
            anchor = message_by_id(
                target.communication, MessageId(intent.reply_to_message_id)
            )
            if anchor is None or anchor.channel_id != intent.channel_id:
                raise PermissionError(
                    "A reply must answer a message of the same Channel"
                )
        sender = caller_endpoint(source, caller)
        if not target.communication.is_member(intent.channel_id, sender):
            raise PermissionError(
                "Context sender is not a member of the referenced Channel"
            )
        return ReferencedChannelTarget(
            owner_context_id=expected_owner,
            sender_endpoint_id=sender,
            endpoints=tuple(
                target.communication.endpoint(member.endpoint_id).endpoint
                for member in target.communication.memberships
                if member.channel_id == intent.channel_id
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
        source_files: AgentSubmissionFiles,
        native_request_flags: RequestFlags | None,
    ) -> JsonObject | None:
        if self._coordinator.held_by_current_task():
            return await self._send_channel_held(
                caller,
                intent,
                expected_owner=expected_owner,
                delivery_targets=delivery_targets,
                expected_members=expected_members,
                source_files=source_files,
                native_request_flags=native_request_flags,
            )
        async with self._coordinator.hold():
            return await self._send_channel_held(
                caller,
                intent,
                expected_owner=expected_owner,
                delivery_targets=delivery_targets,
                expected_members=expected_members,
                source_files=source_files,
                native_request_flags=native_request_flags,
            )

    async def _send_channel_held(
        self,
        caller: ContextCaller,
        intent: ChannelSendIntent,
        *,
        expected_owner: ContextId,
        delivery_targets: tuple[DirectDeliveryTarget, ...],
        expected_members: tuple[EndpointId, ...],
        source_files: AgentSubmissionFiles,
        native_request_flags: RequestFlags | None,
    ) -> JsonObject | None:
        self._coordinator.require_held()
        source = await self._access.validate_channel_send(caller, intent)
        owners = {
            item.source_context_id
            for item in source.conversation_inputs
            if item.channel_id == intent.channel_id
            and item.source_context_id != caller.context_id
        }
        if not owners:
            return None
        if owners != {expected_owner}:
            raise ValueError(
                "A referenced Channel requires exactly one canonical owner"
            )
        return await self._send_held(
            caller,
            source,
            context_id=next(iter(owners)),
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
            source_files=source_files,
            native_request_flags=native_request_flags,
            alert=intent.alert,
        )

    async def _send_held(
        self,
        caller: ContextCaller,
        source: ContextState,
        *,
        context_id: ContextId,
        channel_id: ChannelId,
        content: TextMessageContent,
        files: tuple[str, ...],
        reply_to: MessageId | None,
        delivery_targets: tuple[DirectDeliveryTarget, ...] = (),
        expected_members: tuple[EndpointId, ...] | None = None,
        expected_sender: EndpointId | None = None,
        source_files: AgentSubmissionFiles | None = None,
        native_request_flags: RequestFlags | None = None,
        alert: bool = False,
    ) -> JsonObject:
        command_id = CommandId(
            derive_intent_digest(
                "context.send", caller.model_dump_json(), str(context_id)
            )
        )
        message_id = derive_message_id(command_id, 0)
        target = await self._access.target(caller, context_id, FileAccess.READ_WRITE)
        target.communication.channel(channel_id)
        sender = caller_endpoint(source, caller)
        if expected_sender is not None and sender != expected_sender:
            raise PermissionError("Context sender changed after preparation")
        if not target.communication.is_member(channel_id, sender):
            raise PermissionError(
                "Context sender is not a member of the target Channel"
            )
        if (
            expected_members is not None
            and tuple(
                sorted(
                    member.endpoint_id
                    for member in target.communication.memberships
                    if member.channel_id == channel_id
                )
            )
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
            return receipt
        operation = source.operations.require(caller.operation_id)
        if caller.run_id is None:
            claim = calling_code(source, operation)
            if claim is None or source_files is None:
                raise PermissionError("Context send requires its canonical CodeRun")
            origin = None
            code_run_id = str(claim.code_run_id)
            request_flags = (
                native_request_flags if target.record.layer is AgentRole.CHILD else None
            )
        else:
            step_id = source.operations.origin_step_id(operation)
            if step_id is None:
                raise ValueError("Context send requires its canonical originating Step")
            origin = CommunicationOrigin(
                context_id=caller.context_id,
                run_id=caller.run_id,
                step_id=step_id,
            )
            code_run_id = None
            request_flags = run_flags(source.run(caller.run_id))
        occurred_at = self._clock()
        attachments = []
        seen = set()
        for index, path in enumerate(dict.fromkeys(files)):
            if path.startswith("result:"):
                attachment = await self.result_attachment(
                    caller, MessageId(path.removeprefix("result:"))
                )
                if caller.context_id == context_id:
                    attachments.append(attachment)
                    continue
                resources = self._resources(caller.context_id)
                file_bytes = resources.read(attachment.resource_id)
                media_type = resources.resolve_record(attachment.resource_id).media_type
                name = attachment.name
            else:
                item = await (source_files or self._files).read_held(caller, path)
                key = item.canonical_path or path
                if key in seen:
                    continue
                seen.add(key)
                file_bytes, media_type, name = item.content, item.media_type, item.name
            resource_id = await self._resources(context_id).register(
                idempotency_key=IdempotencyKey(
                    derive_intent_digest(
                        "context.send.file", str(command_id), str(index)
                    )
                ),
                data=file_bytes,
                media_type=media_type,
                occurred_at=occurred_at,
            )
            attachments.append(ResourceAttachment(resource_id=resource_id, name=name))
        await self._access.submit_target(
            caller,
            context_id,
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=channel_id,
                    sender_endpoint_id=sender,
                    content=content,
                    attachments=tuple(attachments),
                    message_id=message_id,
                    occurred_at=occurred_at,
                    reply_to=reply_to,
                    delivery_targets=delivery_targets,
                    expected_members=expected_members,
                    origin=origin,
                    code_run_id=code_run_id,
                    request_flags=request_flags,
                    alert=alert,
                ),
            ),
        )
        return receipt
