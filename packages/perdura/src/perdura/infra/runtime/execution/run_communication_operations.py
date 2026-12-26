"""Native Run communication through canonical Context commands and queries."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.workdir import attachment_absolute_path
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.channel import (
    ChannelHistoryIntent,
    ChannelOperation,
    ChannelSendIntent,
    IMSessionBinding,
    IMSessionBindingIntent,
    IMSessionBindingStatus,
    SentMessageDelivery,
    SentMessageDeliveryState,
)
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailOutboundIntent,
    EmailOutboundQueuedReceipt,
    EmailOutboundStatus,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    email_endpoint_id,
    im_session_endpoint_id,
    im_setup_person_endpoint_id,
)
from perdura.abi.plugin.gateway import IMDiscoveredSession, gateway_profile_id
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.messaging_identity import (
    read_im_profiles,
    resolve_im_account,
)
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    MessagingAccountPermissionObject,
    PermissionDeniedError,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.handle_ready import IMActivationDelivery
from perdura.app.channel_views import agent_message_view
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.im_session_attachment import (
    attach_im_session,
    ensure_channel_member,
    im_session_channel_id,
    im_session_conversation_name,
)
from perdura.app.outside_conversations import setup_person_for_conversation
from perdura.app.prepared_communication_targets import (
    StepChannelTargetAuthority,
    channel_target_requirements,
)
from perdura.infra.runtime.execution.attachment_materialization import (
    HeldAttachment,
    materialize_attachments,
)
from perdura.infra.runtime.execution.call_files import CallFiles
from perdura.infra.runtime.execution.recorded_call import RecordedCall
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    REMOVE_MEMBER,
    AddChannelMember,
    RemoveChannelMember,
)
from perdura.kernel.communication.channel_reads import channel_messages, reply_thread
from perdura.kernel.communication.channel_rows import (
    channel_members,
    channel_owner,
    channel_row,
    endpoint_row,
    is_member,
    message_row,
    operator_channel,
)
from perdura.kernel.communication.command_support import (
    owned_message_command_id,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    new_post,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
    EmailDeliveryTarget,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    CommunicationEndpoint,
    EmailEndpointDescriptor,
    ImEndpointDescriptor,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.context.code_run_state import CodeRunId, code_run_submitter
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.operation_source import (
    CodeRunOperationSource,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import (
    ENDPOINT,
    MESSAGE,
    OPERATION,
    RESOURCE,
    context_of,
)
from perdura.kernel.delivery.models import GreetedActivation
from perdura.kernel.delivery.send_rows import unreached_author
from perdura.kernel.inbox.claims import calling_code, code_of_call
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.kernel.messaging.rows import RowReader
from perdura.kernel.operation.outbound_rows import (
    MessageSend,
    SendState,
    sends_of_messages,
)
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
)
from pydantic import BaseModel, ConfigDict


class RunIMAdmission(Protocol):
    def session_descriptor(
        self, *, platform: str, name: str, chat_id: str
    ) -> ImEndpointDescriptor: ...


class PreparedChannelSend(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    intent: ChannelSendIntent
    attachments: tuple[ResourceAttachment, ...]
    targets: tuple[DirectDeliveryTarget, ...]
    members: tuple[EndpointId, ...]


class PreparedChannelHistory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: ChannelOperation
    intent: ChannelHistoryIntent


class PreparedIMChannelBinding(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: ChannelOperation
    intent: IMSessionBindingIntent
    descriptor: ImEndpointDescriptor
    account: MessagingAccountPermissionObject


class PreparedCrossContextChannelSend(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    intent: ChannelSendIntent
    target_context_id: ContextId
    targets: tuple[DirectDeliveryTarget, ...]
    members: tuple[EndpointId, ...]
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]


@dataclass(frozen=True)
class RunCommunicationOperations:
    context: RecordedCall
    filesystem_projection: ContextFilesystemProjection
    im_admission: RunIMAdmission
    source: CodeRunOperationSource

    @property
    def sender_endpoint_id(self) -> EndpointId:
        return context_endpoint_id(self.context.context_id)

    def _calling_code(self, rows: RowReader) -> CodeRunId:
        """The code a message states as its source, which may have ended since."""

        call = rows.get(OPERATION, str(self.source.operation_id))
        claim = None if call is None else calling_code(rows, call)
        if claim is None:
            raise PermissionError("The code that made this call has ended")
        return claim.code_run_id

    def _require_member(self, rows: RowReader, *, channel_id: ChannelId) -> None:
        channel_row(rows, channel_id)
        if not is_member(rows, channel_id, self.sender_endpoint_id):
            raise PermissionError("The Agent is not a member of this Channel")

    async def channel_requirements(
        self,
        ctx: StepKernelCtx,
        channel_id: ChannelId,
        level: PermissionLevel,
        *,
        additional_endpoint_ids: tuple[EndpointId, ...] = (),
    ) -> tuple[
        tuple[PermissionRequirement, ...],
        tuple[PermissionRequirement, ...],
        tuple[DirectDeliveryTarget, ...],
        tuple[EndpointId, ...],
    ]:
        def reached(
            rows: RowReader,
        ) -> tuple[ContextId, tuple[CommunicationEndpoint, ...]]:
            self._require_member(rows, channel_id=channel_id)
            members = {
                member.endpoint_id: member
                for member in channel_members(rows, channel_id)
            }
            for endpoint_id in additional_endpoint_ids:
                if endpoint_id not in members:
                    members[endpoint_id] = endpoint_row(rows, endpoint_id).endpoint
            return channel_owner(rows, channel_id), tuple(members.values())

        owner, endpoints = await self.context.read(reached)
        return await channel_target_requirements(
            StepChannelTargetAuthority(ctx),
            channel_owner=owner,
            channel_id=channel_id,
            sender_endpoint_id=self.sender_endpoint_id,
            endpoints=endpoints,
            level=level,
        )

    async def prepare_channel(
        self,
        operation: ChannelOperation,
        arguments: JsonObject,
        ctx: StepKernelCtx,
        *,
        files: CallFiles,
        instance_root: Path,
    ) -> PreparedEffectPort:
        if operation in {
            ChannelOperation.ATTACH_IM_SESSION,
            ChannelOperation.DETACH_IM_SESSION,
        }:
            intent = IMSessionBindingIntent.model_validate(arguments)
            account = await resolve_im_account(
                ctx, platform=intent.platform, name=intent.name
            )
            descriptor = await self._session_descriptor(
                platform=intent.platform,
                name=intent.name,
                chat_id=intent.chat_id,
                account=account,
            )
            if (
                descriptor.profile_owner != account.owner
                or descriptor.profile_id
                != gateway_profile_id(
                    account.owner, account.platform, account.profile_name
                )
            ):
                raise PermissionError("IM binding targets another account owner")
            descriptor = descriptor.model_copy(
                update={
                    "name": im_session_conversation_name(
                        intent.title, intent.display_name
                    )
                }
            )
            channel_id = im_session_channel_id(
                self.context.context_id,
                im_session_endpoint_id(intent.platform, intent.name, intent.chat_id),
            )
            account_requirement = PermissionRequirement(
                object=account, level=PermissionLevel.READ_WRITE
            )
            channel_requirement = PermissionRequirement(
                object=ChannelPermissionObject(
                    instance_id=ctx.instance_id,
                    context_id=self.context.context_id,
                    channel_id=channel_id,
                ),
                level=PermissionLevel.READ_WRITE,
            )
            return PreparedEffect(
                provider_input=PreparedIMChannelBinding(
                    operation=operation,
                    intent=intent,
                    descriptor=descriptor,
                    account=account,
                ),
                _execute=self._execute_im_binding,
                requirements=(account_requirement, channel_requirement),
                ownership=(channel_requirement,),
            )
        if operation is ChannelOperation.SEND:
            intent = ChannelSendIntent.model_validate(arguments)
            await self.context.read(
                partial(_require_reply_in_its_channel, intent=intent)
            )
            requirements, ownership, targets, members = await self.channel_requirements(
                ctx, intent.channel_id, PermissionLevel.READ_WRITE
            )
            await ctx.require_permissions(
                requirements,
                ownership=ownership,
                reason="Send to every exact Channel counterpart before reading outgoing files",
            )
            attachments = await files.stage_attachments(intent.files)
            return PreparedEffect(
                provider_input=PreparedChannelSend(
                    intent=intent,
                    attachments=attachments,
                    targets=targets,
                    members=members,
                ),
                _execute=self._execute_channel_send,
                requirements=requirements,
                ownership=ownership,
            )
        intent = ChannelHistoryIntent.model_validate(arguments)
        if operation is ChannelOperation.THREAD and not intent.reply_to_message_id:
            raise ValueError("Channel thread requires its exact reply anchor")
        requirements, ownership, _targets, _members = await self.channel_requirements(
            ctx, intent.channel_id, PermissionLevel.READ
        )
        return PreparedEffect(
            provider_input=PreparedChannelHistory(operation=operation, intent=intent),
            _execute=partial(
                self._execute_channel_history, instance_root=instance_root
            ),
            requirements=requirements,
            ownership=ownership,
        )

    async def require_delivery_accounts(
        self, ctx: StepKernelCtx, targets: tuple[DirectDeliveryTarget, ...]
    ) -> None:
        """Refuse code's message when an account that must deliver it is withdrawn.

        Delivery refuses it too, but later: the call would report a message
        that never leaves.
        """

        accounts = tuple(
            PermissionRequirement(
                object=binding.account, level=PermissionLevel.READ_WRITE
            )
            for target in targets
            if isinstance(target.provider_target, ImDeliveryTarget)
            and isinstance(
                binding := target.provider_target.binding,
                PreparedAccountDeliveryBinding,
            )
        )
        withdrawn = await ctx.live_permissions.resolve(accounts, ownership=accounts)
        if withdrawn.denied:
            raise PermissionDeniedError(withdrawn.denied, refusal=withdrawn.refusal)

    async def _execute_channel_send(
        self, prepared: PreparedChannelSend, ctx: StepKernelCtx
    ) -> JsonObject:
        intent = prepared.intent
        await self.context.read(
            partial(self._require_member, channel_id=intent.channel_id)
        )
        await self.require_delivery_accounts(ctx, prepared.targets)
        posted = await self._post_channel_text(
            channel_id=intent.channel_id,
            sender_endpoint_id=self.sender_endpoint_id,
            text=str(intent.text),
            reply_to=MessageId(intent.reply_to_message_id)
            if intent.reply_to_message_id
            else None,
            attachments=prepared.attachments,
            delivery_targets=prepared.targets,
            expected_members=prepared.members,
            command_id=self.context.command_id(ChannelOperation.SEND.value),
            alert=intent.alert,
        )
        return await self.context.read(partial(self._receipt, posted=posted))

    async def _execute_channel_history(
        self,
        prepared: PreparedChannelHistory,
        ctx: StepKernelCtx,
        *,
        instance_root: Path,
    ) -> JsonObject:
        await self.context.read(
            partial(self._require_member, channel_id=prepared.intent.channel_id)
        )
        return await channel_history_page(
            self.context,
            prepared.operation,
            prepared.intent,
            instance_root=instance_root,
            private_root=self.filesystem_projection.shared_root,
        )

    async def attach_im_session_for_activation(
        self,
        arguments: JsonObject,
        *,
        session: IMDiscoveredSession,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
    ) -> JsonValue:
        async with self.context.coordinator.hold():
            await self.context.validate("im.activate_for_context", arguments)
            if arguments != {
                "platform": session.platform,
                "name": session.name,
                "chat_id": session.session_id,
                "greeting": arguments.get("greeting"),
            }:
                raise ContextAccessDenied(
                    "IM activation session does not match its recorded profile"
                )
            return await self._activation_binding(session, account, ctx)

    async def _activation_binding(
        self,
        session: IMDiscoveredSession,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        descriptor = await self._session_descriptor(
            platform=session.platform,
            name=session.name,
            chat_id=session.session_id,
            account=account,
        )
        if (
            descriptor.profile_owner != account.owner
            or descriptor.profile_id
            != gateway_profile_id(account.owner, account.platform, account.profile_name)
        ):
            raise PermissionError(
                "Activation binding differs from its prepared account"
            )
        intent = IMSessionBindingIntent(
            platform=session.platform,
            name=session.name,
            chat_id=session.session_id,
            title=session.title,
            display_name=session.display_name,
        )
        descriptor = descriptor.model_copy(
            update={
                "name": im_session_conversation_name(
                    session.title, session.display_name
                )
            }
        )
        channel_id = im_session_channel_id(
            self.context.context_id,
            im_session_endpoint_id(session.platform, session.name, session.session_id),
        )
        channel = PermissionRequirement(
            object=ChannelPermissionObject(
                instance_id=ctx.instance_id,
                context_id=self.context.context_id,
                channel_id=channel_id,
            ),
            level=PermissionLevel.READ_WRITE,
        )
        await ctx.require_permissions(
            (
                PermissionRequirement(object=account, level=PermissionLevel.READ_WRITE),
                channel,
            ),
            ownership=(channel,),
            reason="Bind the exact prepared IM conversation to this Context",
        )
        return await self._execute_im_binding(
            PreparedIMChannelBinding(
                operation=ChannelOperation.ATTACH_IM_SESSION,
                intent=intent,
                descriptor=descriptor,
                account=account,
            ),
            ctx,
        )

    async def _execute_im_binding(
        self, prepared: PreparedIMChannelBinding, ctx: StepKernelCtx
    ) -> JsonObject:
        intent = prepared.intent
        if (
            await resolve_im_account(ctx, platform=intent.platform, name=intent.name)
            != prepared.account
        ):
            raise PermissionError("IM account changed after binding preparation")
        current = await self._session_descriptor(
            platform=intent.platform,
            name=intent.name,
            chat_id=intent.chat_id,
            account=prepared.account,
        )
        if (
            current.profile_id,
            current.profile_owner,
            current.platform,
            current.connection,
            current.session,
        ) != (
            prepared.descriptor.profile_id,
            prepared.descriptor.profile_owner,
            prepared.descriptor.platform,
            prepared.descriptor.connection,
            prepared.descriptor.session,
        ):
            raise PermissionError("IM target changed after preparation")
        endpoint_id = im_session_endpoint_id(
            intent.platform, intent.name, intent.chat_id
        )
        channel_id = im_session_channel_id(self.context.context_id, endpoint_id)
        if prepared.operation is ChannelOperation.ATTACH_IM_SESSION:
            channel_id = await attach_im_session(
                _CallAttachmentTarget(self.context),
                descriptor=prepared.descriptor,
                member_endpoint_id=self.sender_endpoint_id,
            )
            status = IMSessionBindingStatus.ATTACHED
        else:
            if await self.context.read(
                lambda rows: is_member(rows, channel_id, self.sender_endpoint_id)
            ):
                command_id = self.context.command_id(
                    ChannelOperation.DETACH_IM_SESSION.value
                )
                await self.context.submit(
                    Command(
                        command_id=command_id,
                        name=REMOVE_MEMBER,
                        data=RemoveChannelMember(
                            channel_id=channel_id,
                            endpoint_id=self.sender_endpoint_id,
                            message_id=derive_message_id(command_id, 0),
                            occurred_at=self.context.clock(),
                        ),
                    )
                )
            status = IMSessionBindingStatus.DISCOVERED
        return {
            "status": status.value,
            "channel_id": str(channel_id),
            # A detached session has no owner to state.
            "owner_context_id": (
                str(self.context.context_id)
                if status is IMSessionBindingStatus.ATTACHED
                else None
            ),
            "session_id": intent.chat_id,
            "platform": intent.platform,
            "name": intent.name,
        }

    async def _post_channel_text(
        self,
        *,
        channel_id: ChannelId,
        sender_endpoint_id: EndpointId,
        text: str,
        reply_to: MessageId | None,
        command_id: CommandId,
        alert: bool = False,
        delivery_targets: tuple[DirectDeliveryTarget, ...] = (),
        expected_members: tuple[EndpointId, ...] | None = None,
        attachments: tuple[ResourceAttachment, ...] = (),
        greets_for: GreetedActivation | None = None,
    ) -> PostedCommunicationMessage:
        """Commit one text Message whose identity is ``command_id``'s."""

        message_id = derive_message_id(command_id, 0)
        await self.context.submit(
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=new_post(
                    message_id,
                    channel_id=channel_id,
                    sender=sender_endpoint_id,
                    says=text,
                    at=self.context.clock(),
                    reply_to=reply_to,
                    attachments=attachments,
                    alert=alert,
                    code_run_id=await self.context.read(self._calling_code),
                    delivery_targets=delivery_targets,
                    greets_for=greets_for,
                    expected_members=expected_members,
                ),
            ),
        )
        return await self.context.read(partial(message_row, message_id=message_id))

    async def accepted_channel_send_result(
        self, arguments: JsonObject
    ) -> JsonObject | None:
        """Receipt if this SEND already committed ``communication.message_posted``.

        The derived MessageId is the same identity ``_channel_send`` would have
        posted. A ceiling kill after that commit, or a submit that returned
        then was cancelled while building the receipt, is Agent success.
        """

        await self.context.require_recorded(ChannelOperation.SEND.value, arguments)
        message_id = derive_message_id(
            self.context.command_id(ChannelOperation.SEND.value), 0
        )

        def accepted(rows: RowReader) -> JsonObject | None:
            posted = rows.get(MESSAGE, str(message_id))
            return None if posted is None else self._receipt(rows, posted=posted)

        return await self.context.read(accepted)

    def _receipt(
        self, rows: RowReader, *, posted: PostedCommunicationMessage
    ) -> JsonObject:
        text = (
            posted.content.text
            if isinstance(posted.content, TextMessageContent)
            else ""
        )
        sends = sends_of_messages(rows, (posted.message_id,)).get(posted.message_id, ())
        unreached = unreached_author(rows, posted)
        delivery_state = (
            _SEND_RECEIPT_DELIVERY_STATE[_delivery(posted.message_id, sends).state]
            if unreached is None
            else "failed"
        )
        return {
            "channel_id": str(posted.channel_id),
            "message_id": str(posted.message_id),
            "text": text,
            "files": [
                str(
                    attachment_absolute_path(
                        self.filesystem_projection.shared_root,
                        str(attachment.resource_id),
                        attachment.name,
                    )
                )
                for attachment in posted.attachments
            ],
            "reply_to_message_id": (
                str(posted.reply_to) if posted.reply_to is not None else ""
            ),
            "delivery_state": delivery_state,
            "delivery_error": unreached or "",
            "provider_delivery_state": delivery_state,
            "delivery_id": str(sends[0].operation_id) if sends else "",
            "provider_message_id": "",
        }

    def im_session_binding(
        self, *, platform: str, name: str, chat_id: str
    ) -> IMSessionBinding:
        """Whether one IM session is attached to this Context, and through what."""

        self.context.read_at_once(self.context.recorded)
        endpoint_id = im_session_endpoint_id(platform, name, chat_id)
        channel_id = im_session_channel_id(self.context.context_id, endpoint_id)
        if not self.context.read_at_once(
            lambda rows: (
                is_member(rows, channel_id, endpoint_id)
                and is_member(rows, channel_id, self.sender_endpoint_id)
            )
        ):
            return IMSessionBinding(status=IMSessionBindingStatus.DISCOVERED)
        return IMSessionBinding(
            status=IMSessionBindingStatus.ATTACHED,
            channel_id=channel_id,
            owner_context_id=self.context.context_id,
        )

    def im_session_of_channel(self, channel_id: str) -> EndpointId | None:
        """The IM session a Channel of this Context was attached for, if any.

        A session Channel's identity is derived from its Context and session
        endpoint, so the endpoint is the member whose derived Channel is this one.
        """

        self.context.read_at_once(self.context.recorded)
        return self.context.read_at_once(
            partial(_session_of_channel, channel_id=ChannelId(channel_id))
        )

    def _owned_message_command_id(
        self, *, channel_id: ChannelId, identity: str
    ) -> CommandId:
        """The command identity of the one Message a Context owns under a name.

        It names no call: a later call of the Context derives the same
        MessageId and finds the Message without the Channel's history.
        """

        return owned_message_command_id(self.context.context_id, channel_id, identity)

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        """The provider delivery of the Message posted under an identity."""

        self.context.read_at_once(self.context.recorded)
        return self.context.read_at_once(
            partial(
                self._owned_delivery,
                channel_id=ChannelId(channel_id),
                message_id=derive_message_id(
                    self._owned_message_command_id(
                        channel_id=ChannelId(channel_id), identity=identity
                    ),
                    0,
                ),
            )
        )

    def _owned_delivery(
        self, rows: RowReader, *, channel_id: ChannelId, message_id: MessageId
    ) -> SentMessageDelivery | None:
        posted = rows.get(MESSAGE, str(message_id))
        if posted is None:
            return None
        if posted.sender_endpoint_id != self.sender_endpoint_id:
            raise PermissionError("Owned Message belongs to another Context")
        self._require_member(rows, channel_id=channel_id)
        return _delivery(
            message_id, sends_of_messages(rows, (message_id,)).get(message_id, ())
        )

    def setup_conversations(
        self, account: MessagingAccountPermissionObject
    ) -> tuple[IMDiscoveredSession, ...]:
        return tuple(
            IMDiscoveredSession(
                platform=account.platform,
                name=account.profile_name,
                session_id=descriptor.session,
            )
            for row in self.context.read_at_once(lambda rows: tuple(rows.all(ENDPOINT)))
            if isinstance((descriptor := row.endpoint.descriptor), ImEndpointDescriptor)
            and descriptor.session is not None
            and descriptor.setup_account == account
            and descriptor.setup_person
            and descriptor.owner_context_id == self.context.context_id
            and descriptor.profile_id
            == gateway_profile_id(account.owner, account.platform, account.profile_name)
        )

    async def _session_descriptor(
        self,
        *,
        platform: str,
        name: str,
        chat_id: str,
        account: MessagingAccountPermissionObject,
    ) -> ImEndpointDescriptor:
        for row in await self.context.read(lambda rows: tuple(rows.all(ENDPOINT))):
            descriptor = row.endpoint.descriptor
            if (
                isinstance(descriptor, ImEndpointDescriptor)
                and descriptor.session == chat_id
                and descriptor.platform == platform
                and descriptor.connection == name
                and descriptor.setup_account == account
                and descriptor.setup_person
                and descriptor.profile_id
                == gateway_profile_id(account.owner, platform, name)
                and descriptor.owner_context_id == self.context.context_id
            ):
                return descriptor
        return self.im_admission.session_descriptor(
            platform=platform, name=name, chat_id=chat_id
        ).model_copy(update={"setup_account": account})

    def setup_person_for_conversation(
        self,
        account: MessagingAccountPermissionObject,
        chat_id: str,
    ) -> str | None:
        return self.context.read_at_once(
            partial(setup_person_for_conversation, account=account, chat_id=chat_id)
        )

    async def post_setup_person_greeting(
        self,
        arguments: JsonObject,
        *,
        person: str,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
        activation_id: OperationId | None = None,
    ) -> IMActivationDelivery:
        async with self.context.coordinator.hold():
            await self.context.validate("im.activate_for_context", arguments)
            if (
                arguments.get("platform") != account.platform
                or arguments.get("name") != account.profile_name
            ):
                raise ContextAccessDenied("Setup-person source names another account")
            if arguments.get("chat_id") is not None:
                raise ContextAccessDenied(
                    "Setup-person activation cannot replace an explicit conversation"
                )
            if (
                await resolve_im_account(
                    ctx, platform=account.platform, name=account.profile_name
                )
                != account
            ):
                raise ContextAccessDenied(
                    "Setup-person account changed after preparation"
                )
            _service, config = await read_im_profiles(ctx, account.platform)
            if not any(
                profile.name == account.profile_name
                and profile.enabled
                and profile.setup_principal == person
                for profile in config.profiles
            ):
                raise ContextAccessDenied(
                    "Setup-person activation requires its verified counterpart"
                )
            greeting = arguments.get("greeting")
            if not isinstance(greeting, str) or not greeting.strip():
                raise ValueError("Activation requires a non-empty caller greeting")
            return await self._greet_setup_person(
                person=person,
                text=greeting,
                account=account,
                activation_id=activation_id,
            )

    async def _greet_setup_person(
        self,
        *,
        person: str,
        text: str,
        account: MessagingAccountPermissionObject,
        activation_id: OperationId | None = None,
    ) -> IMActivationDelivery:
        descriptor = ImEndpointDescriptor(
            kind=EndpointKind.IM,
            platform=account.platform,
            connection=account.profile_name,
            session=None,
            name=account.profile_name,
            owner_context_id=self.context.context_id,
            profile_id=gateway_profile_id(
                account.owner, account.platform, account.profile_name
            ),
            profile_owner=account.owner,
            setup_person=person,
            setup_account=account,
        )
        channel_id = await attach_im_session(
            _CallAttachmentTarget(self.context),
            descriptor=descriptor,
            member_endpoint_id=self.sender_endpoint_id,
        )
        # A call greets once: a greeting that failed is sent again by a new call.
        identity = f"im-setup-person-verification:{self.context.operation_id}"
        existing = self.owned_message_delivery(
            channel_id=str(channel_id), identity=identity
        )
        if existing is None:
            endpoint_id = im_setup_person_endpoint_id(
                account.platform, account.profile_name, person
            )
            posted = await self._post_channel_text(
                channel_id=channel_id,
                sender_endpoint_id=self.sender_endpoint_id,
                text=text,
                reply_to=None,
                command_id=self._owned_message_command_id(
                    channel_id=channel_id, identity=identity
                ),
                greets_for=_greeted(activation_id, account, channel_id),
                delivery_targets=(
                    DirectDeliveryTarget(
                        endpoint_id=endpoint_id,
                        provider_target=ImDeliveryTarget(
                            kind=DeliveryTargetKind.IM,
                            provider=account.platform,
                            chat_id=None,
                            setup_person=person,
                            profile_id=descriptor.profile_id,
                            profile_owner=account.owner,
                            binding=PreparedAccountDeliveryBinding(account=account),
                        ),
                    ),
                ),
            )
            message_id = posted.message_id
        else:
            message_id = existing.message_id
        return IMActivationDelivery(
            channel_id=channel_id,
            message_id=message_id,
            setup_person_conversation=True,
            setup_person=person,
        )

    async def post_owned_message(
        self,
        *,
        channel_id: str,
        identity: str,
        text: str,
        account: MessagingAccountPermissionObject,
        activation_id: OperationId | None = None,
    ) -> SentMessageDelivery:
        """Post one text Message under an identity and state its delivery.

        A Message already posted under it with this text is answered from
        committed state. Another text is refused: nothing of it would be sent.
        """

        async with self.context.coordinator.hold():
            await self.context.live_held()
            existing = self.owned_message_delivery(
                channel_id=channel_id, identity=identity
            )
            if existing is not None:
                posted = await self.context.read(
                    partial(message_row, message_id=MessageId(existing.message_id))
                )
                if (
                    not isinstance(posted.content, TextMessageContent)
                    or posted.content.text != text
                ):
                    raise ValueError(
                        f"Nothing was sent: identity {identity!r} already names a "
                        "Message with another text in this Channel. Post a new "
                        "Message under a new identity"
                    )
                return existing
            owned_channel_id = ChannelId(channel_id)
            sender_endpoint_id = self.sender_endpoint_id

            def counterpart(rows: RowReader) -> CommunicationEndpoint | None:
                self._require_member(rows, channel_id=owned_channel_id)
                endpoint_id = _session_of_channel(rows, channel_id=owned_channel_id)
                return (
                    None
                    if endpoint_id is None
                    else endpoint_row(rows, endpoint_id).endpoint
                )

            endpoint = await self.context.read(counterpart)
            if endpoint is None:
                raise ValueError(
                    "Verification requires one exact attached IM counterpart"
                )
            descriptor = endpoint.descriptor
            if (
                not isinstance(descriptor, ImEndpointDescriptor)
                or descriptor.profile_owner != account.owner
                or descriptor.platform != account.platform
                or descriptor.connection != account.profile_name
            ):
                raise ValueError(
                    "Verification target differs from its prepared account"
                )
            targets = (
                DirectDeliveryTarget(
                    endpoint_id=endpoint.endpoint_id,
                    provider_target=ImDeliveryTarget(
                        kind=DeliveryTargetKind.IM,
                        provider=descriptor.platform,
                        chat_id=descriptor.session or descriptor.connection,
                        profile_id=descriptor.profile_id,
                        profile_owner=descriptor.profile_owner,
                        binding=PreparedAccountDeliveryBinding(account=account),
                    ),
                ),
            )
            posted = await self._post_channel_text(
                channel_id=owned_channel_id,
                sender_endpoint_id=sender_endpoint_id,
                text=text,
                reply_to=None,
                delivery_targets=targets,
                command_id=self._owned_message_command_id(
                    channel_id=owned_channel_id, identity=identity
                ),
                greets_for=_greeted(activation_id, account, owned_channel_id),
            )
            return await self.context.read(partial(_sent, message_id=posted.message_id))

    async def ensure_member(
        self,
        *,
        channel_id: ChannelId,
        endpoint_id: EndpointId,
    ) -> None:
        await ensure_channel_member(
            _CallAttachmentTarget(self.context),
            channel_id=channel_id,
            endpoint_id=endpoint_id,
        )

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        async with self.context.coordinator.hold():
            await self.context.live_held()
            code = await self.context.read(
                partial(code_of_call, operation_id=self.source.operation_id)
            )
            execution = intent.route.execution
            if execution.context_id != self.context.context_id or (
                execution.run_id is not None
                and (code is None or execution.run_id != code_run_submitter(code))
            ):
                raise ValueError(
                    "Outbound Email route must belong to its submitting execution"
                )
            # Its send is the Context's own from here on.
            intent = intent.model_copy(
                update={
                    "route": intent.route.model_copy(
                        update={
                            "execution": execution.model_copy(update={"run_id": None})
                        }
                    )
                }
            )
            channel = await self.context.read(
                partial(operator_channel, context_id=self.context.context_id)
            )
            if channel is None:
                raise RuntimeError(
                    "Outbound Email requires the operator Channel of its Context; "
                    f"context_id={self.context.context_id!r}"
                )
            addresses = _canonical_email_addresses(intent)
            endpoints = tuple(
                CommunicationEndpoint(
                    endpoint_id=email_endpoint_id(address.address),
                    descriptor=EmailEndpointDescriptor(
                        kind=EndpointKind.EMAIL,
                        mailbox_address=canonical_email_mailbox(address.address),
                    ),
                )
                for address in addresses
            )
            for endpoint in endpoints:
                registered, member = await self.context.read(
                    lambda rows, endpoint_id=endpoint.endpoint_id: (
                        rows.get(ENDPOINT, str(endpoint_id)) is not None,
                        is_member(rows, channel.definition.channel_id, endpoint_id),
                    )
                )
                if not registered:
                    register_command_id = self.context.command_id(
                        f"outbound.register:{endpoint.endpoint_id}"
                    )
                    await self.context.submit(
                        Command(
                            command_id=register_command_id,
                            name=REGISTER_ENDPOINT,
                            data=RegisterEndpoint(
                                endpoint=endpoint,
                                message_id=derive_message_id(register_command_id, 0),
                                occurred_at=self.context.clock(),
                            ),
                        ),
                    )
                if not member:
                    member_command_id = self.context.command_id(
                        f"outbound.add_member:{endpoint.endpoint_id}"
                    )
                    await self.context.submit(
                        Command(
                            command_id=member_command_id,
                            name=ADD_MEMBER,
                            data=AddChannelMember(
                                channel_id=channel.definition.channel_id,
                                endpoint_id=endpoint.endpoint_id,
                                message_id=derive_message_id(member_command_id, 0),
                                occurred_at=self.context.clock(),
                            ),
                        ),
                    )
            command_id = self.context.command_id("outbound.post")
            message_id = derive_message_id(command_id, 0)
            await self.context.submit(
                Command(
                    command_id=command_id,
                    name=POST_MESSAGE,
                    data=new_post(
                        message_id,
                        channel_id=channel.definition.channel_id,
                        sender=self.sender_endpoint_id,
                        says=intent.text or intent.html,
                        at=self.context.clock(),
                        attachments=intent.attachments,
                        code_run_id=await self.context.read(self._calling_code),
                        delivery_targets=(
                            DirectDeliveryTarget(
                                endpoint_id=email_endpoint_id(intent.sender.address),
                                provider_target=EmailDeliveryTarget(
                                    account=intent.account,
                                    credential_selection=intent.credential_selection,
                                    kind=DeliveryTargetKind.EMAIL,
                                    route=intent.route,
                                    subject=intent.subject,
                                    to_endpoint_ids=tuple(
                                        email_endpoint_id(item.address)
                                        for item in intent.to
                                    ),
                                    cc_endpoint_ids=tuple(
                                        email_endpoint_id(item.address)
                                        for item in intent.cc
                                    ),
                                    bcc_endpoint_ids=tuple(
                                        email_endpoint_id(item.address)
                                        for item in intent.bcc
                                    ),
                                    reply_to_endpoint_ids=tuple(
                                        email_endpoint_id(item.address)
                                        for item in intent.reply_to
                                    ),
                                    html=intent.html,
                                    in_reply_to=intent.in_reply_to,
                                    references=intent.references,
                                ),
                            ),
                        ),
                    ),
                ),
            )
            sends = await self.context.read(
                lambda rows: sends_of_messages(rows, (message_id,)).get(message_id, ())
            )
            if len(sends) != 1:
                raise RuntimeError(
                    "Outbound Email requires exactly one durable send; "
                    f"message_id={message_id!r} send_count={len(sends)}"
                )
            return EmailOutboundQueuedReceipt(
                status=EmailOutboundStatus.QUEUED,
                message_id=message_id,
                delivery_id=DeliveryId(sends[0].operation_id),
            )


def _require_reply_in_its_channel(
    rows: RowReader, *, intent: ChannelSendIntent
) -> None:
    if not intent.reply_to_message_id:
        return
    original = rows.get(MESSAGE, str(intent.reply_to_message_id))
    if original is None or original.channel_id != intent.channel_id:
        raise PermissionError("A reply must answer a message of the same Channel")
    author = original.unreached_author
    if author is not None and author.way is not None:
        raise ValueError(
            f"A reply here would not reach {author.name}: nothing was sent. "
            f"Instead, {author.way}"
        )


def _session_of_channel(rows: RowReader, *, channel_id: ChannelId) -> EndpointId | None:
    context_id = context_of(rows).context_id
    return next(
        (
            member.endpoint_id
            for member in channel_members(rows, channel_id)
            if im_session_channel_id(context_id, member.endpoint_id) == channel_id
        ),
        None,
    )


def _sent(rows: RowReader, *, message_id: MessageId) -> SentMessageDelivery:
    return _delivery(
        message_id, sends_of_messages(rows, (message_id,)).get(message_id, ())
    )


def _delivery(
    message_id: MessageId, sends: tuple[MessageSend, ...]
) -> SentMessageDelivery:
    """How one Message fared. A send that waits outranks one that failed."""

    if not sends:
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.NOT_ROUTED
        )
    if any(send.state is SendState.PENDING for send in sends):
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.PENDING
        )
    failed = next((send for send in sends if send.state is not SendState.SENT), None)
    if failed is None:
        return SentMessageDelivery(
            message_id=message_id, state=SentMessageDeliveryState.DELIVERED
        )
    if failed.error is None:
        raise ValueError(
            "A send that did not arrive states no reason; "
            f"message_id={message_id!r} operation_id={failed.operation_id!r}"
        )
    return SentMessageDelivery(
        message_id=message_id,
        state=SentMessageDeliveryState.FAILED,
        error_category=failed.error.category.value,
        error_detail=failed.error.detail,
        possibly_delivered=failed.state is SendState.UNKNOWN
        or failed.error.possibly_delivered,
    )


async def channel_history_page(
    context: RecordedCall,
    operation: ChannelOperation,
    intent: ChannelHistoryIntent,
    *,
    instance_root: Path,
    private_root: Path,
) -> JsonObject:
    """One page of a Channel's messages, or of one reply thread in it."""

    cursor = MessageId(intent.cursor) if intent.cursor else None
    named = intent.reply_to_message_id
    if operation is not ChannelOperation.MESSAGES and not named:
        raise ValueError("Channel thread requires its exact reply anchor")

    def page(
        rows: ContextRows,
    ) -> tuple[JsonObject, tuple[HeldAttachment, ...]]:
        if operation is ChannelOperation.MESSAGES:
            root = None
            shown = channel_messages(
                rows, intent.channel_id, limit=intent.limit, cursor=cursor
            )
        else:
            root, shown = reply_thread(
                rows,
                intent.channel_id,
                MessageId(named or ""),
                limit=intent.limit,
                cursor=cursor,
            )
        messages = shown.messages if root is None else (root, *shown.messages)
        views = [
            agent_message_view(rows, message, private_root=private_root).model_dump(
                mode="json"
            )
            for message in messages
        ]
        listed: JsonObject = (
            {"messages": views}
            if root is None
            else {"root": views[0], "replies": views[1:]}
        )
        return (
            {
                **listed,
                "has_more": shown.has_more,
                "next_cursor": shown.next_cursor,
            },
            tuple(
                (item, record)
                for message in messages
                for item in message.attachments
                if (record := rows.get(RESOURCE, str(item.resource_id))) is not None
            ),
        )

    answer, attachments = await context.read(page)
    if attachments:
        await to_thread.run_sync(
            partial(
                materialize_attachments,
                attachments,
                instance_root=instance_root,
                context_id=context.context_id,
                private_root=private_root,
            )
        )
    return answer


def required_text(arguments: JsonObject, field: str) -> str:
    value = arguments.get(field)
    normalized = value.strip() if isinstance(value, str) else ""
    if not normalized:
        raise ValueError(
            "Run-owned operation requires non-empty text; "
            f"field={field!r} value={value!r}"
        )
    return normalized


def _canonical_email_addresses(
    intent: EmailOutboundIntent,
) -> tuple[EmailAddress, ...]:
    unique_addresses: dict[str, EmailAddress] = {}
    for address in (
        intent.sender,
        *intent.to,
        *intent.cc,
        *intent.bcc,
        *intent.reply_to,
    ):
        canonical = canonical_email_mailbox(address.address)
        unique_addresses.setdefault(canonical, EmailAddress(address=canonical))
    return tuple(unique_addresses.values())


def _greeted(
    activation_id: OperationId | None,
    account: MessagingAccountPermissionObject,
    channel_id: ChannelId,
) -> GreetedActivation | None:
    if activation_id is None:
        return None
    return GreetedActivation(
        operation_id=activation_id,
        profile_name=account.profile_name,
        channel_id=channel_id,
    )


_SEND_RECEIPT_DELIVERY_STATE = {
    SentMessageDeliveryState.NOT_ROUTED: "delivered",
    SentMessageDeliveryState.PENDING: "queued",
    SentMessageDeliveryState.DELIVERED: "delivered",
    SentMessageDeliveryState.FAILED: "failed",
}


@dataclass(frozen=True)
class _CallAttachmentTarget:
    """The Context of a call, under the identities of that call."""

    call: RecordedCall

    @property
    def context_id(self) -> ContextId:
        return self.call.context_id

    async def read[AnswerT](
        self, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        return await self.call.read(question)

    def command_id(self, operation: str) -> CommandId:
        return self.call.command_id(operation)

    def clock(self) -> OccurredAt:
        return self.call.clock()

    async def submit(self, command: Command) -> None:
        await self.call.submit(command)
