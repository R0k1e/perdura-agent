"""Native Run communication through canonical Context commands and queries."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.workdir import attachment_absolute_path
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import (
    ChannelHistoryIntent,
    ChannelOperation,
    ChannelSendIntent,
    CommunicationOrigin,
    CommunicationSource,
    IMSessionBinding,
    IMSessionBindingIntent,
    IMSessionBindingStatus,
    OperationCommunicationOrigin,
    SentMessageDelivery,
    SentMessageDeliveryState,
)
from perdura.abi.plugin.delivery import DeliveryErrorCategory
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailOutboundIntent,
    EmailOutboundQueuedReceipt,
    EmailOutboundStatus,
)
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    email_endpoint_id,
    im_session_endpoint_id,
    im_setup_person_endpoint_id,
    parse_endpoint_id,
)
from perdura.abi.plugin.gateway import IMDiscoveredSession, gateway_profile_id
from perdura.abi.plugin.host_ports import PreparedEffect, PreparedEffectPort
from perdura.abi.plugin.messaging_identity import (
    resolve_im_account,
)
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    MessagingAccountPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.handle_ready import IMActivationDelivery
from perdura.app.channel_use_cases import agent_channel_message_view
from perdura.app.im_session_attachment import (
    attach_im_session,
    ensure_channel_member,
    im_session_channel_id,
    im_session_conversation_name,
)
from perdura.app.interaction_use_cases import sent_message_delivery
from perdura.app.prepared_communication_targets import channel_target_requirements
from perdura.infra.runtime.execution.run_work_operations import RunMessageContext
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    REMOVE_MEMBER,
    AddChannelMember,
    RemoveChannelMember,
)
from perdura.kernel.communication.endpoint_commands import (
    REGISTER_ENDPOINT,
    RegisterEndpoint,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    DirectDeliveryTarget,
    PostCommunicationMessage,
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
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    ChannelHistoryResolution,
    channel_by_id,
    context_operator_channel,
    message_by_id,
    resolve_channel_history,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    CommunicationTransitionError,
)
from perdura.kernel.communication.reply_queries import reply_thread_for_channel
from perdura.kernel.context.filesystem import ContextFilesystemProjection
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.admitted_history import retained_visible_message_ids
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.idempotency import derive_message_id
from perdura.primitive.email_identity import canonical_email_mailbox
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    ResourceId,
    RunId,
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


@dataclass(frozen=True)
class RunCommunicationOperations:
    context: RunMessageContext
    filesystem_projection: ContextFilesystemProjection
    registered_files: tuple[ResourceId, ...]
    channel_history: ChannelHistoryResolution
    im_admission: RunIMAdmission
    operation_origin: OperationCommunicationOrigin | None = None

    @property
    def sender_endpoint_id(self) -> EndpointId:
        return self.context.snapshot().run(self.context.run_id).responsible_endpoint_id

    @property
    def origin(self) -> CommunicationSource:
        if self.operation_origin is not None:
            if (
                self.operation_origin.context_id,
                self.operation_origin.run_id,
                self.operation_origin.step_id,
            ) != (self.context.context_id, self.context.run_id, self.context.step_id):
                raise PermissionError(
                    "Held operation provenance does not match its execution source"
                )
            return self.operation_origin
        return CommunicationOrigin(
            context_id=self.context.context_id,
            run_id=self.context.run_id,
            step_id=self.context.step_id,
        )

    def require_member(self, channel_id: ChannelId) -> None:
        state = self.context.snapshot().communication
        state.channel(channel_id)
        if not state.is_member(channel_id, self.sender_endpoint_id):
            raise PermissionError("Run responsible endpoint is not a Channel member")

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
        self.require_member(channel_id)
        state = self.context.snapshot()
        owners = {
            item.source_context_id
            for item in state.conversation_inputs
            if item.channel_id == channel_id
            and item.source_context_id != self.context.context_id
        }
        if len(owners) > 1:
            raise ValueError("A Channel requires one canonical owning Context")
        owner = next(iter(owners)) if owners else self.context.context_id
        endpoints = tuple(
            state.communication.endpoint(item.endpoint_id).endpoint
            for item in state.communication.memberships
            if item.channel_id == channel_id
        )
        existing = {endpoint.endpoint_id for endpoint in endpoints}
        endpoints = (
            *endpoints,
            *(
                state.communication.endpoint(endpoint_id).endpoint
                for endpoint_id in additional_endpoint_ids
                if endpoint_id not in existing
            ),
        )
        return await channel_target_requirements(
            ctx,
            channel_owner=owner,
            channel_id=channel_id,
            sender_endpoint_id=self.sender_endpoint_id,
            endpoints=endpoints,
            level=level,
        )

    def _require_reply_reaches_its_author(self, intent: ChannelSendIntent) -> None:
        if not intent.reply_to_message_id:
            return
        answered = message_by_id(
            self.context.snapshot().communication,
            MessageId(intent.reply_to_message_id),
        )
        if answered is None:
            return
        author = parse_endpoint_id(answered.sender_endpoint_id)
        if author is not None and author.kind is EndpointKind.EMAIL:
            raise ValueError(
                "This message came by mail, and a reply here would not reach "
                f"{author.mailbox_address}: nothing was sent. Open the mail as its "
                "text says and await message.reply(body=...) on it"
            )

    async def prepare_channel(
        self, operation: ChannelOperation, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        if operation in {
            ChannelOperation.ATTACH_IM_SESSION,
            ChannelOperation.DETACH_IM_SESSION,
        }:
            intent = IMSessionBindingIntent.model_validate(arguments)
            account = await resolve_im_account(
                ctx, platform=intent.platform, name=intent.name
            )
            descriptor = self._session_descriptor(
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
            self._require_reply_reaches_its_author(intent)
            requirements, ownership, targets, members = await self.channel_requirements(
                ctx, intent.channel_id, PermissionLevel.READ_WRITE
            )
            await ctx.require_permissions(
                requirements,
                ownership=ownership,
                reason="Send to every exact Channel counterpart before reading outgoing files",
            )
            attachments = await require_run_owned_operations(ctx).stage_attachments(
                intent.files
            )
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
            _execute=self._execute_channel_history,
            requirements=requirements,
            ownership=ownership,
        )

    async def _execute_channel_send(
        self, prepared: PreparedChannelSend, ctx: StepKernelCtx
    ) -> JsonObject:
        intent = prepared.intent
        self.require_member(intent.channel_id)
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
        return self._channel_send_receipt(posted)

    async def _execute_channel_history(
        self, prepared: PreparedChannelHistory, ctx: StepKernelCtx
    ) -> JsonObject:
        intent = prepared.intent
        state = self.context.snapshot()
        self.require_member(intent.channel_id)
        before = MessageId(intent.cursor) if intent.cursor else None
        retained = self._retained_message_ids(state)
        if prepared.operation is ChannelOperation.MESSAGES:
            page = resolve_channel_history(
                state.communication,
                intent.channel_id,
                limit=intent.limit,
                before_message_id=before,
                resolution=self.channel_history,
                retained_message_ids=retained,
            )
            return {
                "messages": [
                    agent_channel_message_view(
                        message,
                        state=state,
                        private_root=self.filesystem_projection.shared_root,
                    ).model_dump(mode="json")
                    for message in page.messages
                ],
                "has_more": page.has_more,
                "next_cursor": page.next_before_message_id,
            }
        if not intent.reply_to_message_id:
            raise ValueError("Channel thread requires its exact reply anchor")
        page = reply_thread_for_channel(
            state.communication,
            intent.channel_id,
            MessageId(intent.reply_to_message_id),
            limit=intent.limit,
            cursor=before,
            retained_message_ids=retained,
        )
        return {
            "root": agent_channel_message_view(
                page.root,
                state=state,
                private_root=self.filesystem_projection.shared_root,
            ).model_dump(mode="json"),
            "replies": [
                agent_channel_message_view(
                    message,
                    state=state,
                    private_root=self.filesystem_projection.shared_root,
                ).model_dump(mode="json")
                for message in page.replies
            ],
            "has_more": page.has_more,
            "next_cursor": page.next_cursor,
        }

    def _retained_message_ids(self, state: ContextState) -> frozenset[MessageId] | None:
        """Identities recorded visible inside the reading Step's admitted window.

        ``None`` is the retrievable past, which applies no filter. A withdrawn
        past passes the recorded set, including the reading Step, and never a
        timestamp threshold.
        """

        if self.channel_history is not ChannelHistoryResolution.WITHDRAWN:
            return None
        reading = state.step(self.context.step_id)
        identities = retained_visible_message_ids(
            state,
            reading,
            past_is_retrievable=False,
        )
        return frozenset() if identities is None else identities

    async def activation_binding(
        self,
        session: IMDiscoveredSession,
        account: MessagingAccountPermissionObject,
        ctx: StepKernelCtx,
    ) -> JsonObject:
        descriptor = self._session_descriptor(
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
        current = self._session_descriptor(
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
                _RunAttachmentTarget(self.context),
                descriptor=prepared.descriptor,
                member_endpoint_id=self.sender_endpoint_id,
            )
            status = IMSessionBindingStatus.ATTACHED
        else:
            state = self.context.snapshot().communication
            if channel_by_id(state, channel_id) is not None and state.is_member(
                channel_id, self.sender_endpoint_id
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
            "owner_context_id": str(self.context.context_id),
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
    ) -> PostedCommunicationMessage:
        """Commit one text Message whose identity is ``command_id``'s."""

        message_id = derive_message_id(command_id, 0)
        await self.context.submit(
            Command(
                command_id=command_id,
                name=POST_MESSAGE,
                data=PostCommunicationMessage(
                    channel_id=channel_id,
                    sender_endpoint_id=sender_endpoint_id,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT,
                        text=text,
                    ),
                    attachments=attachments,
                    message_id=message_id,
                    occurred_at=self.context.clock(),
                    reply_to=reply_to,
                    origin=self.origin,
                    delivery_targets=delivery_targets,
                    expected_members=expected_members,
                    alert=alert,
                ),
            ),
        )
        return self.context.snapshot().communication.posted_message(message_id)

    def accepted_channel_send_result(self, arguments: JsonObject) -> JsonObject | None:
        """Receipt if this SEND already committed ``communication.message_posted``.

        The derived MessageId is the same identity ``_channel_send`` would have
        posted. A ceiling kill after that commit, or a submit that returned
        then was cancelled while building the receipt, is Agent success.
        """

        del arguments
        message_id = derive_message_id(
            self.context.command_id(ChannelOperation.SEND.value), 0
        )
        try:
            posted = self.context.snapshot().communication.posted_message(message_id)
        except CommunicationTransitionError:
            return None
        return self._channel_send_receipt(posted)

    def _channel_send_receipt(self, posted: PostedCommunicationMessage) -> JsonObject:
        text = (
            posted.content.text
            if isinstance(posted.content, TextMessageContent)
            else ""
        )
        state = self.context.snapshot()
        snapshot_delivery = state.delivery
        deliveries = tuple(
            record
            for record in snapshot_delivery.deliveries
            if record.message_id == posted.message_id
        )
        delivery_state = _SEND_RECEIPT_DELIVERY_STATE[
            sent_message_delivery(snapshot_delivery, posted.message_id).state
        ]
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
            "provider_delivery_state": delivery_state,
            "delivery_id": str(deliveries[0].delivery_id) if deliveries else "",
            "provider_message_id": "",
        }

    def im_session_binding(
        self, *, platform: str, name: str, chat_id: str
    ) -> IMSessionBinding:
        """Whether one IM session is attached to this Run, and through what."""

        endpoint_id = im_session_endpoint_id(platform, name, chat_id)
        channel_id = im_session_channel_id(self.context.context_id, endpoint_id)
        communication = self.context.snapshot().communication
        if (
            channel_by_id(communication, channel_id) is None
            or not communication.is_member(channel_id, endpoint_id)
            or not communication.is_member(channel_id, self.sender_endpoint_id)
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

        communication = self.context.snapshot().communication
        return next(
            (
                membership.endpoint_id
                for membership in communication.memberships
                if membership.channel_id == channel_id
                and im_session_channel_id(
                    self.context.context_id, membership.endpoint_id
                )
                == channel_id
            ),
            None,
        )

    def _owned_message_command_id(
        self, *, channel_id: ChannelId, identity: str
    ) -> CommandId:
        """The command identity of the one Message a Run owns under a name.

        It names the Run, the Channel and the identity and nothing of the
        Operation that posts, so every Operation of the Run derives the same
        MessageId and none needs the Channel's history to find the Message.
        """

        return owned_message_command_id(
            self.context.context_id, self.context.run_id, channel_id, identity
        )

    def owned_message_delivery(
        self, *, channel_id: str, identity: str
    ) -> SentMessageDelivery | None:
        """The provider delivery of the Message this Run posted under an identity."""

        message_id = derive_message_id(
            self._owned_message_command_id(
                channel_id=ChannelId(channel_id), identity=identity
            ),
            0,
        )
        snapshot = self.context.snapshot()
        posted = message_by_id(snapshot.communication, message_id)
        if posted is None:
            return None
        if posted.origin is None or (
            posted.origin.context_id,
            posted.origin.run_id,
        ) != (self.context.context_id, self.context.run_id):
            raise PermissionError("Owned Message belongs to another Context or Run")
        self.require_member(ChannelId(channel_id))
        return sent_message_delivery(snapshot.delivery, message_id)

    def setup_conversations(
        self, account: MessagingAccountPermissionObject
    ) -> tuple[IMDiscoveredSession, ...]:
        return tuple(
            IMDiscoveredSession(
                platform=account.platform,
                name=account.profile_name,
                session_id=descriptor.session,
            )
            for row in self.context.snapshot().communication.endpoints
            if isinstance((descriptor := row.endpoint.descriptor), ImEndpointDescriptor)
            and descriptor.session is not None
            and descriptor.setup_account == account
            and descriptor.setup_person
            and descriptor.owner_context_id == self.context.context_id
            and descriptor.profile_id
            == gateway_profile_id(account.owner, account.platform, account.profile_name)
        )

    def _session_descriptor(
        self,
        *,
        platform: str,
        name: str,
        chat_id: str,
        account: MessagingAccountPermissionObject,
    ) -> ImEndpointDescriptor:
        for row in self.context.snapshot().communication.endpoints:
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
        for row in self.context.snapshot().communication.endpoints:
            descriptor = row.endpoint.descriptor
            if (
                isinstance(descriptor, ImEndpointDescriptor)
                and descriptor.session == chat_id
                and descriptor.setup_account == account
                and descriptor.setup_person
                and descriptor.owner_context_id == self.context.context_id
                and descriptor.profile_id
                == gateway_profile_id(
                    account.owner, account.platform, account.profile_name
                )
            ):
                return descriptor.setup_person
        return None

    async def post_setup_person_greeting(
        self,
        *,
        person: str,
        text: str,
        account: MessagingAccountPermissionObject,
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
            _RunAttachmentTarget(self.context),
            descriptor=descriptor,
            member_endpoint_id=self.sender_endpoint_id,
        )
        generation = 0
        identity = f"im-setup-person-verification:{generation}"
        existing = self.owned_message_delivery(
            channel_id=str(channel_id), identity=identity
        )
        while (
            existing is not None
            and existing.state is SentMessageDeliveryState.FAILED
            and not existing.possibly_delivered
            and existing.error_category
            != DeliveryErrorCategory.UNSUPPORTED_CAPABILITY.value
        ):
            generation += 1
            identity = f"im-setup-person-verification:{generation}"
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
    ) -> SentMessageDelivery:
        """Post one text Message under an identity and state its delivery.

        The identity's command is submitted at most once: a Message already
        posted under it is answered from committed state, whatever ``text``
        this call carries, so one command identity never meets a second
        payload.
        """

        existing = self.owned_message_delivery(channel_id=channel_id, identity=identity)
        if existing is not None:
            return existing
        owned_channel_id = ChannelId(channel_id)
        communication = self.context.snapshot().communication
        communication.channel(owned_channel_id)
        sender_endpoint_id = self.sender_endpoint_id
        if not communication.is_member(owned_channel_id, sender_endpoint_id):
            raise PermissionError(
                "RunCommunicationOperations.post_owned_message: sender is not a "
                f"channel member; context_id={self.context.context_id!r} "
                f"channel_id={channel_id!r}"
            )
        endpoint_id = self.im_session_of_channel(channel_id)
        if endpoint_id is None:
            raise ValueError("Verification requires one exact attached IM counterpart")
        descriptor = communication.endpoint(endpoint_id).endpoint.descriptor
        if (
            not isinstance(descriptor, ImEndpointDescriptor)
            or descriptor.profile_owner != account.owner
            or descriptor.platform != account.platform
            or descriptor.connection != account.profile_name
        ):
            raise ValueError("Verification target differs from its prepared account")
        targets = (
            DirectDeliveryTarget(
                endpoint_id=endpoint_id,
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
        )
        return sent_message_delivery(
            self.context.snapshot().delivery, posted.message_id
        )

    async def _ensure_member(
        self,
        *,
        channel_id: ChannelId,
        endpoint_id: EndpointId,
    ) -> None:
        await ensure_channel_member(
            _RunAttachmentTarget(self.context),
            channel_id=channel_id,
            endpoint_id=endpoint_id,
        )

    async def submit_outbound_email(
        self, intent: EmailOutboundIntent
    ) -> EmailOutboundQueuedReceipt:
        execution = intent.route.execution
        if (execution.context_id, execution.run_id) != (
            self.context.context_id,
            self.context.run_id,
        ):
            raise ValueError("Outbound Email route must belong to its submitting Run")
        state_before = self.context.snapshot()
        communication = state_before.communication
        channel = context_operator_channel(
            communication,
            self.context.context_id,
        )
        if channel is None:
            raise RuntimeError(
                "Run-owned outbound communication requires the canonical operator Channel; "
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
            current = self.context.snapshot().communication
            if endpoint.endpoint_id not in {
                item.endpoint.endpoint_id for item in current.endpoints
            }:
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
            current_after_registration = self.context.snapshot().communication
            if not current_after_registration.is_member(
                channel.definition.channel_id, endpoint.endpoint_id
            ):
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
                data=PostCommunicationMessage(
                    channel_id=channel.definition.channel_id,
                    sender_endpoint_id=self.sender_endpoint_id,
                    content=TextMessageContent(
                        kind=MessageContentKind.TEXT,
                        text=intent.text or intent.html,
                    ),
                    attachments=intent.attachments,
                    message_id=message_id,
                    occurred_at=self.context.clock(),
                    reply_to=None,
                    origin=self.origin,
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
        deliveries = tuple(
            record
            for record in self.context.snapshot().delivery.deliveries
            if record.message_id == message_id
        )
        if len(deliveries) != 1:
            raise RuntimeError(
                "Run-owned outbound communication requires exactly one durable delivery; "
                f"message_id={message_id!r} delivery_count={len(deliveries)}"
            )
        return EmailOutboundQueuedReceipt(
            status=EmailOutboundStatus.QUEUED,
            message_id=message_id,
            delivery_id=deliveries[0].delivery_id,
        )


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


_SEND_RECEIPT_DELIVERY_STATE = {
    SentMessageDeliveryState.NOT_ROUTED: "delivered",
    SentMessageDeliveryState.PENDING: "queued",
    SentMessageDeliveryState.DELIVERED: "delivered",
    SentMessageDeliveryState.FAILED: "failed",
}


def owned_message_command_id(
    context_id: ContextId, run_id: RunId, channel_id: ChannelId, identity: str
) -> CommandId:
    if not identity.strip():
        raise ValueError("An owned Message needs a non-empty identity")
    return CommandId(
        f"run-owned-message:{len(context_id)}:{context_id}:{len(run_id)}:{run_id}:{len(channel_id)}:{channel_id}:{identity}"
    )


@dataclass(frozen=True)
class _RunAttachmentTarget:
    """A Run's own Context, under the identities of its current operation."""

    run: RunMessageContext

    @property
    def context_id(self) -> ContextId:
        return self.run.context_id

    async def communication(self) -> CommunicationState:
        return self.run.snapshot().communication

    def command_id(self, operation: str) -> CommandId:
        return self.run.command_id(operation)

    def clock(self) -> OccurredAt:
        return self.run.clock()

    async def submit(self, command: Command) -> None:
        await self.run.submit(command)
