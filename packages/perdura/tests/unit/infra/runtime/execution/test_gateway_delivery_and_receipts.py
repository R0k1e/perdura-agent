"""Recovered durable delivery, provider capability, email, and end-to-end behavior.

Delivery runs through the real ``DurableDeliveryExecutor`` and the real delivery
deciders/reducers; provider mapping runs through the real
``ProductionProviderDeliveryPortResolver``. Only the outermost provider SDK edge
(IM transport, SMTP/IMAP adapter) is replaced by a boundary double.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from helpers.actor_deadline import actor_test_deadline
from helpers.communication_state import complete_communication
from helpers.context_execution import responsible_descriptor
from helpers.email_delivery import email_delivery_credentials
from helpers.gateway_identity import NoGatewaySpecReads
from helpers.im_delivery import prepared_im_delivery_binding, require_fixture_im_account
from helpers.instance_state import build_empty_instance_settings
from helpers.json_narrowing import as_dict, as_list
from helpers.long_context_history import long_context
from helpers.native_active_run import native_active_run
from helpers.native_publication import NativePublication
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from helpers.prepared_communication import prepared_channel
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.execution.workdir import attachment_absolute_path
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.delivery import DeliveryErrorCategory, DeliveryPolicy
from perdura.abi.plugin.email import (
    EmailAddress,
    EmailBinding,
    EmailBindingId,
    EmailConnection,
    EmailEvent,
    EmailExecutionOwner,
    EmailMessageDetail,
    EmailMessageSummary,
    EmailOperationContext,
    EmailOutboundMessage,
    EmailSendConfirmation,
    MaterializedEmailTransport,
    PreparedEmailTransport,
    email_connection_identity,
)
from perdura.abi.plugin.email_credentials import (
    prepare_email_credentials,
    resolve_email_credentials,
)
from perdura.abi.plugin.endpoint import (
    DASHBOARD_CONNECTION,
    DASHBOARD_PLATFORM,
    EndpointKind,
    context_endpoint_id,
    dashboard_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    GatewayProfile,
    IMAccountPermissionIdentity,
    IMEvent,
    IMMediaKind,
    IMMessageRef,
    IMProviderSpec,
    IMSendRequest,
    IMSendResult,
    IMSendStatus,
    IMSetupSessionStartRequest,
    IMSetupSessionState,
    IMSetupSessionStatus,
    ResolvedMessageAttachment,
    gateway_profile_id,
)
from perdura.abi.plugin.gateway_setup_state import im_setup_state_output
from perdura.abi.plugin.interaction import ApprovalInteraction, Interaction
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.messaging_identity import (
    EmailServiceIdentity,
    email_account_from_profile,
)
from perdura.abi.plugin.ownership import IMProfileOwner
from perdura.abi.plugin.permission import (
    ChannelPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.plugin.resource import MediaType, ResourceDigest
from perdura.abi.plugin.security import SecretMaskedError
from perdura.abi.resource_attachment import ResourceAttachment
from perdura.abi.tool.communication_message import COMMUNICATION_MESSAGE_HANDLE_TYPE
from perdura.app.delivery_executor import (
    ContextDeliveryResourceReader,
    DeliveryAttachmentPayload,
    DeliveryProviderRequest,
    DurableDeliveryExecutor,
    ProviderDeliveryPort,
)
from perdura.app.email_connection_use_cases import EmailConnectionUseCases
from perdura.app.gateway_ingress_use_cases import normalize_im_event
from perdura.app.gateway_session_use_cases import BackendGatewayCommandAccess
from perdura.app.native_delivery_reference import NativeDeliveryReference
from perdura.app.plugin_host.secret_resolver import SecretResolver
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.infra.runtime.context_resources import ContextResourceServices
from perdura.infra.runtime.execution.operation_executor import (
    RunOwnedOperationExecutor,
)
from perdura.infra.runtime.gateway.email_operation_port import (
    CreatedEmailAdapter,
    StandardEmailOperationPort,
)
from perdura.infra.runtime.gateway.im_operation_port import CoordinatedIMOperationPort
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID, InstanceState
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    DirectDeliveryTarget,
    PostCommunicationMessage,
    decide_post_message,
)
from perdura.kernel.communication.messages import (
    DeliveryRequested,
    DeliveryTargetKind,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
    PreparedAccountDeliveryBinding,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MessageContentKind,
    PostedCommunicationMessage,
    TextMessageContent,
)
from perdura.kernel.communication.policy import plan_provider_deliveries
from perdura.kernel.communication.reducer import (
    ChannelMembership,
    ChannelProjection,
    CommunicationState,
    EndpointProjection,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.delivery.commands import (
    RECORD_OUTCOME,
    START_ATTEMPT,
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
    RecordDeliveryOutcome,
    StartDeliveryAttempt,
    decide_record_outcome,
    decide_start_attempt,
)
from perdura.kernel.delivery.models import (
    DeliveryError,
    DeliveryPhase,
    DeliveryRecord,
    DeliveryState,
)
from perdura.kernel.delivery.reducer import (
    reduce_delivery_abandoned,
    reduce_delivery_attempted,
    reduce_delivery_failed,
    reduce_delivery_succeeded,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.instance.gateways import (
    InstanceGatewayState,
    RegisterEmailConnection,
    SetEmailBinding,
    decide_register_email_connection,
    decide_set_email_binding,
    reduce_gateway_message,
)
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.kernel.resource.models import (
    ByteCount,
    ResourceRecord,
    ResourceScope,
    ResourceState,
    canonical_resource_locator,
)
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_REQUEST,
    RecordSyscallExecutionStarted,
    RecordSyscallRequest,
)
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.plugins.builtin.telegram.provider import build_provider_spec
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    DeliveryId,
    EmailConnectionId,
    EndpointId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    ResourceId,
    RunId,
)

_EMAIL_EXECUTION_OWNER = EmailExecutionOwner(
    context_id=ContextId("long-context"), run_id=RunId("run-0")
)

_CONTEXT = ContextId("long-context")
_RUN = RunId("run-0")
_PLATFORM = "telegram"
_CONNECTION = "main"
_CHAT = "chat-1"
_CHANNEL = ChannelId("channel-1")
_MESSAGE = MessageId("message-1")
_DELIVERY = DeliveryId("delivery-1")
_DIGEST = ResourceDigest("a" * 64)


_DELIVERY_IDENTITY = IMAccountPermissionIdentity(
    principal="synthetic-sdk-sender", service="https://synthetic-im.example.test"
)


async def _already_prepared(state, target):
    """Isolate scoped transport startup; actual provider protocol remains exercised."""


async def _unexpected_secret_resolution(state, run_id):
    raise AssertionError("These delivery cases carry no secret references")


def _policy(max_attempts: int = 1) -> DeliveryPolicy:
    return DeliveryPolicy(
        timeout_seconds=5.0, max_attempts=max_attempts, backoff_seconds=()
    )


def _im_target() -> ImDeliveryTarget:
    return ImDeliveryTarget(
        kind=DeliveryTargetKind.IM,
        provider=_PLATFORM,
        chat_id=_CHAT,
        profile_id=gateway_profile_id(
            IMProfileOwner.context(_CONTEXT), _PLATFORM, _CONNECTION
        ),
        profile_owner=IMProfileOwner.context(_CONTEXT),
        binding=prepared_im_delivery_binding(
            owner=IMProfileOwner.context(_CONTEXT),
            platform=_PLATFORM,
            name=_CONNECTION,
            identity=_DELIVERY_IDENTITY,
        ),
    )


def _im_spec(platform: str) -> IMProviderSpec:
    """A minimal adapter-transport IM Gateway spec for resolver registration."""
    return IMProviderSpec(
        platform=platform,
        connect_tool_name=f"{platform}.connect",
        connect_description="test provider",
        connect_signature="",
        delivery_policy=_policy(),
    )


def _session_endpoint() -> EndpointId:
    return im_session_endpoint_id(_PLATFORM, _CONNECTION, _CHAT)


def _resource_record() -> ResourceRecord:
    return ResourceRecord(
        resource_id=ResourceId("resource-1"),
        digest=_DIGEST,
        size=ByteCount(11),
        media_type=MediaType("image/jpeg"),
        locator=canonical_resource_locator(_DIGEST),
    )


class _ContextResources:
    """Canonical same-Context Resource authority for delivery attachment bytes."""

    def __init__(self, *, record: ResourceRecord, content: bytes) -> None:
        self._record = record
        self._content = content
        self.reads: list[ResourceId] = []

    def resolve_record(self, resource_id: ResourceId) -> ResourceRecord:
        if resource_id != self._record.resource_id:
            raise AssertionError(f"unknown resource; resource_id={resource_id!r}")
        return self._record

    def read(self, resource_id: ResourceId) -> bytes:
        self.reads.append(resource_id)
        return self._content


@dataclass
class _DeliveryRuntime:
    """DeliveryRuntime that reduces every command through the real delivery FSM."""

    state: ContextState
    policy: DeliveryPolicy
    resources: _ContextResources | None = None
    commands: list[Command] = field(default_factory=list)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        assert context_id == _CONTEXT
        return self.state

    def command_time(self) -> OccurredAt:
        return OccurredAt(10.0)

    def new_deadline(self) -> LocalDeadline:
        return actor_test_deadline()

    def context_resource_service(self, context_id: ContextId) -> _ContextResources:
        assert context_id == _CONTEXT
        if self.resources is None:
            raise AssertionError("this delivery must not read Context resources")
        return self.resources

    async def submit(
        self, context_id: ContextId, command: Command, *, deadline: LocalDeadline
    ) -> AppendReceipt:
        del deadline
        assert context_id == _CONTEXT
        self.commands.append(command)
        delivery = self.state.delivery
        if command.name == START_ATTEMPT:
            start = StartDeliveryAttempt.model_validate(command.data)
            delivery = reduce_delivery_attempted(
                delivery, decide_start_attempt(start, delivery, self.policy)
            )
        elif command.name == RECORD_OUTCOME:
            outcome = RecordDeliveryOutcome.model_validate(command.data)
            decision = decide_record_outcome(outcome, delivery, self.policy)
            if decision.succeeded is not None:
                delivery = reduce_delivery_succeeded(delivery, decision.succeeded)
            if decision.failed is not None:
                delivery = reduce_delivery_failed(delivery, decision.failed)
            if decision.abandoned is not None:
                delivery = reduce_delivery_abandoned(
                    delivery, decision.abandoned, at=self.command_time()
                )
        else:
            raise AssertionError(f"unexpected delivery command; name={command.name!r}")
        self.state = self.state.model_copy(update={"delivery": delivery})
        position = LogPosition(len(self.commands))
        return AppendReceipt(
            first_position=position,
            last_position=position,
            message_ids=(MessageId(f"committed-{position}"),),
        )


def _context_state(
    *,
    content: object | None = None,
    attachments: tuple[ResourceAttachment, ...] = (),
    resources: tuple[ResourceRecord, ...] = (),
    endpoint_id: EndpointId | None = None,
) -> ContextState:
    posted = PostedCommunicationMessage(
        origin=None,
        message_id=_MESSAGE,
        channel_id=_CHANNEL,
        sender_endpoint_id=context_endpoint_id(_CONTEXT),
        content=content
        if content is not None
        else TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=attachments,
        reply_to=None,
        occurred_at=OccurredAt(1.0),
    )
    record = DeliveryRecord(
        delivery_id=_DELIVERY,
        message_id=_MESSAGE,
        endpoint_id=endpoint_id if endpoint_id is not None else _session_endpoint(),
        provider_target=_im_target(),
    )
    return long_context(
        runs=1,
        steps_per_run=1,
        messages_per_run=0,
    ).state.model_copy(
        update=dict(
            communication=complete_communication(messages=(posted,)),
            delivery=DeliveryState(deliveries=(record,)),
            resources=ResourceState(scope=ResourceScope.CONTEXT, records=resources),
        )
    )


class _RecordingProvider(ProviderDeliveryPort):
    def __init__(self, *, outcome: object | None = None) -> None:
        self.requests: list[tuple[DeliveryProviderRequest, str]] = []
        self._outcome = outcome

    @property
    def supports_idempotency(self) -> bool:
        return True

    async def send(
        self, request: DeliveryProviderRequest, *, idempotency_key: str
    ) -> AcknowledgedDeliveryOutcome | FailedDeliveryOutcome:
        self.requests.append((request, idempotency_key))
        if self._outcome is None:
            return AcknowledgedDeliveryOutcome(receipt={"receipt_id": "provider-1"})
        if isinstance(
            self._outcome, AcknowledgedDeliveryOutcome | FailedDeliveryOutcome
        ):
            return self._outcome
        raise AssertionError("provider outcome must be a typed delivery outcome")


# --- GATEWAY-SALVAGE-002: durable provider delivery, receipt, failure -----


@pytest.mark.anyio
async def test_text_has_one_authority_and_attachments_come_from_context_resources() -> (
    None
):
    record = _resource_record()
    resources = _ContextResources(record=record, content=b"image-bytes")
    runtime = _DeliveryRuntime(
        state=_context_state(
            attachments=(
                ResourceAttachment(resource_id=record.resource_id, name="photo.jpg"),
            ),
            resources=(record,),
        ),
        policy=_policy(),
        resources=resources,
    )
    provider = _RecordingProvider()

    await DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: provider,
        resources=ContextDeliveryResourceReader(runtime),
        prepare_delivery=_already_prepared,
        secret_resolvers=_unexpected_secret_resolution,
        delivery_policies=lambda name, *, state, target: runtime.policy,
    ).catch_up(_CONTEXT)

    request, _ = provider.requests[0]
    assert isinstance(request.content, TextMessageContent)
    assert request.content.text == "hello"
    assert request.attachments[0].content == b"image-bytes"
    assert request.attachments[0].resource == record
    assert resources.reads == [record.resource_id]
    assert set(IMSendRequest.model_fields) & {"text", "body", "message"} == {"text"}


@pytest.mark.anyio
async def test_acknowledgment_commits_one_delivered_outcome_with_a_receipt() -> None:
    runtime = _DeliveryRuntime(state=_context_state(), policy=_policy())
    provider = _RecordingProvider()

    await DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: provider,
        resources=ContextDeliveryResourceReader(runtime),
        prepare_delivery=_already_prepared,
        secret_resolvers=_unexpected_secret_resolution,
        delivery_policies=lambda name, *, state, target: runtime.policy,
    ).catch_up(_CONTEXT)

    committed = runtime.state.delivery.require(_DELIVERY)
    assert committed.phase is DeliveryPhase.SUCCEEDED
    assert committed.provider_receipt is not None
    assert committed.provider_receipt.receipt_id == "provider-1"
    assert len(provider.requests) == 1
    assert [command.name for command in runtime.commands] == [
        START_ATTEMPT,
        RECORD_OUTCOME,
    ]


@pytest.mark.anyio
async def test_provider_failure_commits_one_typed_outcome_and_no_receipt() -> None:
    runtime = _DeliveryRuntime(state=_context_state(), policy=_policy())
    provider = _RecordingProvider(
        outcome=FailedDeliveryOutcome(
            error=DeliveryError(
                category=DeliveryErrorCategory.PROVIDER_REJECTION,
                detail="chat not found",
            )
        )
    )

    await DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: provider,
        resources=ContextDeliveryResourceReader(runtime),
        prepare_delivery=_already_prepared,
        secret_resolvers=_unexpected_secret_resolution,
        delivery_policies=lambda name, *, state, target: runtime.policy,
    ).catch_up(_CONTEXT)

    committed = runtime.state.delivery.require(_DELIVERY)
    assert committed.provider_receipt is None
    assert committed.last_error is not None
    assert committed.last_error.category is DeliveryErrorCategory.PROVIDER_REJECTION
    assert committed.phase is DeliveryPhase.ABANDONED
    assert len(provider.requests) == 1


def test_plain_delivery_targets_the_bound_session_and_broadcast_reaches_each() -> None:
    second_endpoint = im_session_endpoint_id(_PLATFORM, _CONNECTION, "chat-2")
    state = _broadcast_state(second_endpoint)
    reply_parent = MessageId("parent-1")

    produced = decide_post_message(
        PostCommunicationMessage(
            origin=None,
            channel_id=_CHANNEL,
            sender_endpoint_id=context_endpoint_id(_CONTEXT),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="hi"),
            attachments=(),
            message_id=MessageId("broadcast-1"),
            occurred_at=OccurredAt(2.0),
            reply_to=reply_parent,
        ),
        state,
        resources=ResourceState(scope=ResourceScope.CONTEXT),
        resource_validator=lambda endpoint_id, resource_ids, resources: None,
        delivery_planner=plan_provider_deliveries,
    )
    plain = plan_provider_deliveries(
        PostCommunicationMessage(
            origin=None,
            channel_id=_CHANNEL,
            sender_endpoint_id=context_endpoint_id(_CONTEXT),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text="hi"),
            attachments=(),
            message_id=MessageId("plain-1"),
            occurred_at=OccurredAt(2.0),
            reply_to=reply_parent,
            delivery_targets=(
                DirectDeliveryTarget(
                    endpoint_id=_session_endpoint(), provider_target=_im_target()
                ),
            ),
        ),
        state,
    )

    posted, *broadcast_messages = produced
    requested = tuple(
        DeliveryRequested.model_validate(message.data) for message in broadcast_messages
    )
    assert posted.meta.reply_to == reply_parent
    assert {item.endpoint_id for item in requested} == {
        _session_endpoint(),
        second_endpoint,
    }
    assert {item.message_id for item in requested} == {MessageId("broadcast-1")}
    assert len({item.delivery_id for item in requested}) == 2
    assert tuple(draft.endpoint_id for draft in plain) == (_session_endpoint(),)


def _broadcast_state(second_endpoint: EndpointId) -> CommunicationState:
    endpoints = (
        EndpointProjection(
            endpoint=CommunicationEndpoint(
                endpoint_id=context_endpoint_id(_CONTEXT),
                descriptor=responsible_descriptor(_CONTEXT),
            ),
            registered_at=OccurredAt(1.0),
        ),
        *(
            EndpointProjection(
                endpoint=CommunicationEndpoint(
                    endpoint_id=endpoint_id,
                    descriptor=ImEndpointDescriptor(
                        kind=EndpointKind.IM,
                        platform=_PLATFORM,
                        connection=_CONNECTION,
                        session=str(endpoint_id).split(":")[3],
                        name="Session",
                        owner_context_id=_CONTEXT,
                        profile_id=gateway_profile_id(
                            IMProfileOwner.context(_CONTEXT), _PLATFORM, _CONNECTION
                        ),
                        profile_owner=IMProfileOwner.context(_CONTEXT),
                    ),
                ),
                registered_at=OccurredAt(1.0),
            )
            for endpoint_id in (_session_endpoint(), second_endpoint)
        ),
    )
    return complete_communication(
        endpoints=endpoints,
        channels=(
            ChannelProjection(
                definition=ChannelDefinition(
                    channel_id=_CHANNEL,
                    name=ChannelName("Task UI"),
                ),
                created_at=OccurredAt(1.0),
            ),
        ),
        memberships=tuple(
            ChannelMembership(
                channel_id=_CHANNEL, endpoint_id=item.endpoint.endpoint_id
            )
            for item in endpoints
        ),
        messages=(
            PostedCommunicationMessage(
                origin=None,
                message_id=MessageId("parent-1"),
                channel_id=_CHANNEL,
                sender_endpoint_id=context_endpoint_id(_CONTEXT),
                content=TextMessageContent(kind=MessageContentKind.TEXT, text="parent"),
                attachments=(),
                reply_to=None,
                occurred_at=OccurredAt(1.5),
            ),
        ),
    )


@pytest.mark.anyio
async def test_interaction_rendering_follows_capability_and_connection_identity() -> (
    None
):
    im = _CapturingIM()
    resolver = ProductionProviderDeliveryPortResolver(
        im=im, email=_UnusedEmail(), gateway_specs=(_im_spec(_PLATFORM),)
    )
    request = _provider_request(
        endpoint_id=_session_endpoint(),
        content=InteractionRequestContent(
            kind=MessageContentKind.INTERACTION_REQUEST,
            context_id=_CONTEXT,
            run_id=_RUN,
            request=ApprovalRequest(
                goal_epoch=_context_state().record.permission_goal_epoch,
                intent=InteractionIntent.APPROVAL,
                title="Deploy",
                permissions=(
                    PermissionRequest(
                        requirements=(
                            PermissionRequirement(
                                object=ChannelPermissionObject(
                                    instance_id=LOCAL_INSTANCE_ID,
                                    context_id=_CONTEXT,
                                    channel_id=_CHANNEL,
                                ),
                                level=PermissionLevel.READ_WRITE,
                            ),
                        ),
                        reason="Publish the deployment status to this channel",
                    ),
                ),
            ),
        ),
    )

    outcome = await resolver(request.provider_target).send(
        request, idempotency_key="delivery-1:1"
    )

    assert isinstance(outcome, AcknowledgedDeliveryOutcome)
    assert im.calls
    call = im.calls[0]
    assert isinstance(call.interaction, ApprovalInteraction)
    assert call.interaction.title == "Deploy"
    assert call.endpoint_id == str(_session_endpoint())
    assert call.request_message_id == str(_MESSAGE)

    wrong_connection = await resolver(request.provider_target).send(
        request.model_copy(
            update={"endpoint_id": im_session_endpoint_id("feishu", "other", _CHAT)}
        ),
        idempotency_key="delivery-1:2",
    )
    assert isinstance(wrong_connection, FailedDeliveryOutcome)
    assert wrong_connection.error.category is DeliveryErrorCategory.VALIDATION
    assert len(im.calls) == 1


@dataclass
class _IMCall:
    request: IMSendRequest
    endpoint_id: str
    interaction: Interaction | None
    request_message_id: str
    native_delivery: NativeDeliveryReference


class _CapturingIM:
    def __init__(self, *, status: IMSendStatus = IMSendStatus.SENT) -> None:
        self.calls: list[_IMCall] = []
        self._status = status

    @property
    def permission_identity(self) -> IMAccountPermissionIdentity:
        return _DELIVERY_IDENTITY

    def supports_idempotency(self, provider: str) -> bool:
        del provider
        return False

    async def send_delivery(
        self,
        request: IMSendRequest,
        *,
        context_id: ContextId,
        expected_account: object,
        endpoint_id: str,
        interaction: Interaction | None,
        request_message_id: str,
        profile_id,
        profile_owner,
        native_delivery: NativeDeliveryReference | None = None,
    ) -> IMSendResult:
        assert native_delivery is not None
        assert native_delivery.context_id == context_id
        assert str(native_delivery.endpoint_id) == endpoint_id
        assert str(native_delivery.message_id) == request_message_id
        assert isinstance(native_delivery.provider_target, ImDeliveryTarget)
        assert native_delivery.provider_target.chat_id == request.chat_id
        assert native_delivery.provider_target.profile_id == profile_id
        assert native_delivery.provider_target.profile_owner == profile_owner
        assert isinstance(
            native_delivery.provider_target.binding, PreparedAccountDeliveryBinding
        )
        assert native_delivery.provider_target.binding.account == expected_account
        require_fixture_im_account(expected_account, self.permission_identity)
        assert context_id == _CONTEXT
        assert profile_id is not None
        assert profile_owner == IMProfileOwner.context(_CONTEXT)
        self.calls.append(
            _IMCall(
                request=request,
                endpoint_id=endpoint_id,
                interaction=interaction,
                request_message_id=request_message_id,
                native_delivery=native_delivery,
            )
        )
        return IMSendResult(
            status=self._status,
            message_ref=IMMessageRef(chat_id=request.chat_id, message_id="provider-1"),
            raw={},
        )


class _UnusedEmail:
    def __init__(self) -> None:
        self.calls: list[object] = []

    async def send_delivery(
        self,
        *,
        connection_id: EmailConnectionId,
        message: EmailOutboundMessage,
        attachments: tuple[ResolvedMessageAttachment, ...],
    ) -> EmailSendConfirmation:
        del connection_id, attachments
        self.calls.append(message)
        raise AssertionError("this contract must not reach the Email provider")


def _provider_request(
    *,
    endpoint_id: EndpointId,
    content: object | None = None,
    attachments: tuple[DeliveryAttachmentPayload, ...] = (),
    target: object | None = None,
) -> DeliveryProviderRequest:
    return DeliveryProviderRequest(
        context_id=_CONTEXT,
        delivery_id=_DELIVERY,
        message_id=_MESSAGE,
        attempt=AttemptOrdinal(1),
        endpoint_id=endpoint_id,
        provider_target=target if target is not None else _im_target(),
        content=content
        if content is not None
        else TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=attachments,
    )


# --- GATEWAY-SALVAGE-008: provider send capability policy -----------------


@pytest.mark.anyio
async def test_unsupported_media_fails_before_any_provider_side_effect() -> None:
    im = _CapturingIM()
    resolver = ProductionProviderDeliveryPortResolver(
        im=im, email=_UnusedEmail(), gateway_specs=(_im_spec(_PLATFORM),)
    )
    record = _resource_record().model_copy(
        update={"media_type": MediaType("video/mp4")}
    )
    request = _provider_request(
        endpoint_id=_session_endpoint(),
        attachments=(
            DeliveryAttachmentPayload(
                attachment=ResourceAttachment(
                    resource_id=record.resource_id, name="clip.mp4"
                ),
                resource=record,
                content=b"video-bytes",
            ),
        ),
    )
    assert IMMediaKind.VIDEO not in _declared_media(_PLATFORM)

    outcome = await resolver(request.provider_target).send(
        request, idempotency_key="delivery-1:1"
    )

    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.category is DeliveryErrorCategory.UNSUPPORTED_CAPABILITY


def _declared_media(platform: str) -> frozenset[IMMediaKind]:
    del platform
    return build_provider_spec(host_configured_egress).supported_media


@pytest.mark.anyio
async def test_unsupported_content_fails_before_any_provider_side_effect() -> None:
    im = _CapturingIM()
    resolver = ProductionProviderDeliveryPortResolver(
        im=im, email=_UnusedEmail(), gateway_specs=(_im_spec(_PLATFORM),)
    )
    request = _provider_request(
        endpoint_id=_session_endpoint(),
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
            ),
        ),
    )

    outcome = await resolver(request.provider_target).send(
        request, idempotency_key="delivery-1:1"
    )
    unknown = await resolver(
        ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider="not-registered",
            chat_id=_CHAT,
            profile_id=gateway_profile_id(
                IMProfileOwner.context(_CONTEXT), "not-registered", _CONNECTION
            ),
            profile_owner=IMProfileOwner.context(_CONTEXT),
            binding=prepared_im_delivery_binding(
                owner=IMProfileOwner.context(_CONTEXT),
                platform="not-registered",
                name=_CONNECTION,
                identity=_DELIVERY_IDENTITY,
            ),
        )
    ).send(request, idempotency_key="delivery-1:2")

    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.category is DeliveryErrorCategory.UNSUPPORTED_CAPABILITY
    assert isinstance(unknown, FailedDeliveryOutcome)
    assert unknown.error.category is DeliveryErrorCategory.UNSUPPORTED_CAPABILITY


@pytest.mark.anyio
async def test_supported_requests_select_the_runtime_profile_by_connection() -> None:
    im = _CapturingIM()
    resolver = ProductionProviderDeliveryPortResolver(
        im=im, email=_UnusedEmail(), gateway_specs=(_im_spec(_PLATFORM),)
    )
    endpoint_id = im_session_endpoint_id(_PLATFORM, "backup", "chat-77")

    outcome = await resolver(
        ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider=_PLATFORM,
            chat_id="chat-77",
            profile_id=gateway_profile_id(
                IMProfileOwner.context(_CONTEXT), _PLATFORM, "backup"
            ),
            profile_owner=IMProfileOwner.context(_CONTEXT),
            binding=prepared_im_delivery_binding(
                owner=IMProfileOwner.context(_CONTEXT),
                platform=_PLATFORM,
                name="backup",
                identity=_DELIVERY_IDENTITY,
            ),
        )
    ).send(
        _provider_request(
            endpoint_id=endpoint_id,
            target=ImDeliveryTarget(
                kind=DeliveryTargetKind.IM,
                provider=_PLATFORM,
                chat_id="chat-77",
                profile_id=gateway_profile_id(
                    IMProfileOwner.context(_CONTEXT), _PLATFORM, "backup"
                ),
                profile_owner=IMProfileOwner.context(_CONTEXT),
                binding=prepared_im_delivery_binding(
                    owner=IMProfileOwner.context(_CONTEXT),
                    platform=_PLATFORM,
                    name="backup",
                    identity=_DELIVERY_IDENTITY,
                ),
            ),
        ),
        idempotency_key="delivery-1:1",
    )

    assert isinstance(outcome, AcknowledgedDeliveryOutcome)
    assert im.calls[0].endpoint_id == str(endpoint_id)
    assert im.calls[0].request.chat_id == "chat-77"


@pytest.mark.anyio
async def test_capability_observations_are_attempt_and_result_evidence_only() -> None:
    im = _CapturingIM(status=IMSendStatus.UNSUPPORTED)
    resolver = ProductionProviderDeliveryPortResolver(
        im=im, email=_UnusedEmail(), gateway_specs=(_im_spec(_PLATFORM),)
    )
    request = _provider_request(endpoint_id=_session_endpoint())

    outcome = await resolver(request.provider_target).send(
        request, idempotency_key="delivery-1:1"
    )

    assert isinstance(outcome, FailedDeliveryOutcome)
    assert outcome.error.category is DeliveryErrorCategory.UNSUPPORTED_CAPABILITY
    assert len(im.calls) == 1
    assert im.calls[0].request.idempotency_key == "delivery-1:1"


# --- GATEWAY-SALVAGE-010: email connection, delivery, and failure ---------


def _summary(uid: str) -> EmailMessageSummary:
    return EmailMessageSummary(
        imap_uid=uid,
        rfc_message_id=f"<{uid}@example.com>",
        folder="INBOX",
        subject="Status",
        sender=EmailAddress(address="ops@example.com"),
        unread=True,
    )


@dataclass
class _EmailAdapterDouble:
    name: str = "main"
    connect_error: Exception | None = None
    connected: int = 0
    disconnected: int = 0
    sent: list[EmailOutboundMessage] = field(default_factory=list)
    listed: list[str] = field(default_factory=list)

    async def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error
        self.connected += 1

    async def disconnect(self) -> None:
        self.disconnected += 1

    async def events(self) -> AsyncIterator[EmailEvent]:
        """No test in this file drives inbound consumption; there is nothing to yield.

        Present so this double is a complete `EmailAdapterPort`, not one that
        happens to cover only the operations exercised today.
        """

        return
        yield  # pragma: no cover - makes this an async generator function

    async def acknowledge(self, event: EmailEvent) -> None:
        raise AssertionError("These SDK delivery tests do not consume inbound events")

    async def list_folders(self) -> list[str]:
        return ["INBOX"]

    async def list_messages(
        self, *, folder: str, limit: int, unread_only: bool
    ) -> tuple[list[EmailMessageSummary], int]:
        del limit, unread_only
        self.listed.append(f"{self.name}:{folder}")
        return [_summary(f"{self.name}-1"), _summary(f"{self.name}-2")], 0

    async def get_message(self, *, folder: str, imap_uid: str) -> EmailMessageDetail:
        del folder, imap_uid
        raise AssertionError("this contract never reads a full message body")

    async def mark_read(self, *, folder: str, imap_uid: str) -> None:
        del folder, imap_uid

    async def move(self, *, folder: str, imap_uid: str, target_folder: str) -> None:
        del folder, imap_uid, target_folder

    async def send(
        self,
        message: EmailOutboundMessage,
        *,
        attachments: list[ResolvedMessageAttachment] | None = None,
    ) -> EmailSendConfirmation:
        del attachments
        self.sent.append(message)
        return EmailSendConfirmation(
            rfc_message_id=f"<sent-{len(self.sent)}@example.com>",
            accepted_recipients=tuple(item.address for item in message.to),
            subject=message.subject,
            to=message.to,
        )


@dataclass
class _EmailFactory:
    adapters: dict[str, _EmailAdapterDouble]

    def create(self, *, transport: MaterializedEmailTransport) -> CreatedEmailAdapter:
        credentials = resolve_email_credentials(
            transport.selection.credentials, transport.resolver
        )
        return CreatedEmailAdapter(
            self.adapters[transport.selection.account.profile_name], credentials.mask
        )


def _email_profile(name: str, *, address: str | None = None) -> dict[str, object]:
    return {
        "email_address": address if address is not None else f"{name}@example.com",
        "smtp_host": "smtp.example.test",
        "smtp_port": "587",
        "smtp_security": "starttls",
        "imap_host": "imap.example.test",
        "imap_port": "993",
        "imap_security": "tls",
        "username": {"name": "email-user"},
        "password": {"name": "email-password"},
    }


def _email_transport(
    name: str, *, address: str | None = None
) -> MaterializedEmailTransport:
    """Explicit SDK peer selection; this fixture claims no canonical admission."""
    profile = _email_profile(name, address=address)
    account = email_account_from_profile(
        instance_id=LOCAL_INSTANCE_ID,
        owner=IMProfileOwner.context(_CONTEXT),
        name=name,
        profile=profile,
    )
    selection = email_delivery_credentials(account)
    bindings = {str(binding.name): binding for binding in selection.bindings}
    prepared = PreparedEmailTransport(
        account=account,
        email_address=account.account_identity,
        service=EmailServiceIdentity.model_validate_json(account.service_identity),
        credentials=prepare_email_credentials(profile, bindings),
    )
    return MaterializedEmailTransport(
        prepared,
        SecretResolver(
            _EmailConfig().read_secret_values().get, binding_metadata=bindings.get
        ),
    )


async def _retained_email_transport(
    connection: EmailConnection,
) -> MaterializedEmailTransport:
    selected = _email_transport(connection.name, address=connection.email_address)
    if selected.selection.secret_selection != connection.credential_selection:
        raise PermissionError("This SDK fixture cannot materialize another acquisition")
    return selected


class _EmailConfig:
    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        assert name == "email"
        return {
            "profiles": [
                {
                    "name": profile,
                    "fields": {
                        **_email_profile(profile),
                        "username": "email-user",
                        "password": "email-password",
                    },
                    "secret_refs": {
                        "username": {"name": "email-user"},
                        "password": {"name": "email-password"},
                    },
                }
                for profile in ("main", "second")
            ]
        }

    def read_secret_values(self) -> dict[str, str]:
        return {
            "email-user": "ops",
            "email-password": "secret",  # pragma: allowlist secret
        }


def _email_context() -> EmailOperationContext:
    return EmailOperationContext(
        execution=_EMAIL_EXECUTION_OWNER,
        config=_EmailConfig(),
        owner=IMProfileOwner.context(_CONTEXT),
    )


@pytest.mark.anyio
async def test_unread_email_exposes_summary_and_locator_without_the_body() -> None:
    adapter = _EmailAdapterDouble()
    port = StandardEmailOperationPort(
        _EmailFactory({"main": adapter}), retained_transport=_retained_email_transport
    )
    connected = await port.connect(
        "main",
        _email_context(),
        acquisition_id=OperationId("email-acquire"),
        transport=_email_transport("main"),
    )

    rows = await port.invoke(
        "email.list_messages",
        {"name": "main", "folder": "INBOX", "unread_only": True},
        _email_context(),
        connection=connected.connection,
    )

    assert isinstance(rows, dict)
    messages = rows["messages"]
    assert isinstance(messages, list)
    assert {"text", "html", "attachments"} & set(EmailMessageSummary.model_fields) == (
        set()
    )
    first = messages[0]
    assert isinstance(first, dict)
    assert first["folder"] == "INBOX"
    assert first["imap_uid"] == "main-1"
    assert first["rfc_message_id"] == "<main-1@example.com>"
    assert first["unread"] is True


@dataclass
class _EmailInstanceRuntime(BackendGatewayCommandAccess):
    instance_state: InstanceState = field(
        default_factory=lambda: InstanceState(settings=build_empty_instance_settings())
    )
    committed: list[object] = field(default_factory=list)

    @property
    def state(self) -> InstanceState:
        return self.instance_state

    def command_time(self) -> OccurredAt:
        return OccurredAt(4.0)

    async def submit_instance(self, command: Command) -> AppendReceipt:
        data = command.data
        gateways = self.instance_state.gateways
        if isinstance(data, RegisterEmailConnection):
            message = decide_register_email_connection(data, gateways)
        elif isinstance(data, SetEmailBinding):
            message = decide_set_email_binding(data, gateways)
        else:
            raise AssertionError(f"unexpected command; name={command.name!r}")
        self.committed.append(message)
        self.instance_state = self.instance_state.model_copy(
            update={"gateways": reduce_gateway_message(gateways, message)}
        )
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(1),
            message_ids=(MessageId(str(message.meta.id)),),
        )


@pytest.mark.anyio
async def test_durable_owner_resolution_routes_email_after_restart() -> None:
    runtime = _EmailInstanceRuntime()
    connections = EmailConnectionUseCases(runtime)
    connection = EmailConnection(
        execution=_EMAIL_EXECUTION_OWNER,
        connection_id=email_connection_identity(
            IMProfileOwner.context(_CONTEXT),
            "main",
            _EMAIL_EXECUTION_OWNER,
            acquisition_id=OperationId("email-acquire"),
        ),
        owner=IMProfileOwner.context(_CONTEXT),
        name="main",
        email_address="ops@example.com",
        acquisition_id=OperationId("email-acquire"),
        credential_selection=_email_transport(
            "main", address="ops@example.com"
        ).selection.secret_selection,
    )
    await connections.register(connection, operation_id=OperationId("op-register"))
    await connections.set_binding(
        EmailBinding(
            binding_id=EmailBindingId("email:task-1:email:main:INBOX"),
            connection_id=connection.connection_id,
            channel="channel-email",
            folder="INBOX",
            owner_context_id=_CONTEXT,
        ),
        operation_id=OperationId("op-bind"),
    )

    replayed = InstanceGatewayState()
    for message in runtime.committed:
        replayed = reduce_gateway_message(replayed, message)
    after_restart = EmailConnectionUseCases(
        _EmailInstanceRuntime(
            instance_state=InstanceState(
                settings=build_empty_instance_settings(), gateways=replayed
            ),
        )
    )

    bindings = after_restart.bindings(connection_id=connection.connection_id)
    assert len(bindings) == 1
    assert bindings[0].owner_context_id == _CONTEXT
    assert after_restart.connections(name="main") == (connection,)


@pytest.mark.anyio
async def test_email_connect_failure_disconnects_marks_failed_and_reports_once() -> (
    None
):
    adapter = _EmailAdapterDouble(connect_error=ConnectionError("imap unreachable"))
    port = StandardEmailOperationPort(
        _EmailFactory({"main": adapter}), retained_transport=_retained_email_transport
    )

    with pytest.raises(SecretMaskedError, match="imap unreachable"):
        await port.connect(
            "main",
            _email_context(),
            acquisition_id=OperationId("email-acquire"),
            transport=_email_transport("main"),
        )

    assert adapter.disconnected == 1


@pytest.mark.anyio
async def test_email_order_is_preserved_and_a_stopped_runtime_restarts() -> None:
    adapter = _EmailAdapterDouble()
    port = StandardEmailOperationPort(
        _EmailFactory({"main": adapter}), retained_transport=_retained_email_transport
    )
    connected = await port.connect(
        "main",
        _email_context(),
        acquisition_id=OperationId("email-acquire"),
        transport=_email_transport("main"),
    )
    await port.disconnect(connected.connection, _email_context())

    rows = await port.invoke(
        "email.list_messages",
        {"name": "main"},
        _email_context(),
        connection=connected.connection,
    )

    assert isinstance(rows, dict)
    assert rows["messages"]
    assert adapter.connected == 2


@pytest.mark.anyio
async def test_email_stop_waits_for_streams_and_prevents_post_stop_restart() -> None:
    adapter = _EmailAdapterDouble()
    port = StandardEmailOperationPort(
        _EmailFactory({"main": adapter}), retained_transport=_retained_email_transport
    )
    await port.connect(
        "main",
        _email_context(),
        acquisition_id=OperationId("email-acquire"),
        transport=_email_transport("main"),
    )

    await port.aclose()

    assert adapter.disconnected == 1
    with pytest.raises(RuntimeError, match="stopped"):
        await port.connect(
            "main",
            _email_context(),
            acquisition_id=OperationId("email-acquire"),
            transport=_email_transport("main"),
        )


@pytest.mark.anyio
async def test_email_provider_isolation_preserves_ordered_results_per_connection() -> (
    None
):
    main = _EmailAdapterDouble(name="main")
    second = _EmailAdapterDouble(name="second")
    port = StandardEmailOperationPort(
        _EmailFactory({"main": main, "second": second}),
        retained_transport=_retained_email_transport,
    )
    main_connection = await port.connect(
        "main",
        _email_context(),
        acquisition_id=OperationId("email-acquire"),
        transport=_email_transport("main"),
    )
    second_connection = await port.connect(
        "second",
        _email_context(),
        acquisition_id=OperationId("email-acquire"),
        transport=_email_transport("second"),
    )

    main_rows = await port.invoke(
        "email.list_messages",
        {"name": "main"},
        _email_context(),
        connection=main_connection.connection,
    )
    second_rows = await port.invoke(
        "email.list_messages",
        {"name": "second"},
        _email_context(),
        connection=second_connection.connection,
    )

    main_listed = as_dict(main_rows, description="main listed messages")
    second_listed = as_dict(second_rows, description="second listed messages")
    assert [
        as_dict(row, description="main message")["imap_uid"]
        for row in as_list(main_listed["messages"], description="main messages")
    ] == [
        "main-1",
        "main-2",
    ]
    assert [
        as_dict(row, description="second message")["imap_uid"]
        for row in as_list(second_listed["messages"], description="second messages")
    ] == [
        "second-1",
        "second-2",
    ]
    assert main.listed == ["main:INBOX"]
    assert second.listed == ["second:INBOX"]


# --- GATEWAY-SALVAGE-014: integration delivery and restart lifecycle ------


def test_provider_identity_survives_reply_correlation_and_dashboard_needs_none() -> (
    None
):
    profile = GatewayProfile(
        profile_id=gateway_profile_id(
            IMProfileOwner.context(_CONTEXT), _PLATFORM, _CONNECTION
        ),
        owner=IMProfileOwner.context(_CONTEXT),
        platform=_PLATFORM,
        connection_name=_CONNECTION,
    )
    envelope = normalize_im_event(
        profile,
        IMEvent(
            chat_id=_CHAT,
            sender_id="user-1",
            sender_name="User",
            text="hello",
            message_id="provider-5",
            reply_to_message_id="provider-4",
            raw={},
        ),
        occurred_at=OccurredAt(3.0),
    )
    dashboard_post = PostCommunicationMessage(
        origin=None,
        channel_id=_CHANNEL,
        sender_endpoint_id=dashboard_endpoint_id(str(_RUN)),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="user typed"),
        attachments=(),
        message_id=MessageId("dashboard-1"),
        occurred_at=OccurredAt(4.0),
        reply_to=None,
    )

    assert envelope.provider_reply_to_message_id == "provider-4"
    assert envelope.endpoint_id == _session_endpoint()
    assert str(dashboard_post.sender_endpoint_id) == (
        f"im:{DASHBOARD_PLATFORM}:{DASHBOARD_CONNECTION}:{_RUN}"
    )
    assert dashboard_post.content == TextMessageContent(
        kind=MessageContentKind.TEXT, text="user typed"
    )


def test_agent_visible_gateway_signatures_are_typed_and_exact() -> None:
    methods = tuple(IMSessionHandle.contract.methods)

    assert methods
    for method in methods:
        # CAP-008: a Handle method is a `def`/`async def` declaration naming
        # itself, carrying no receiver.
        assert method.signature.startswith(
            (f"def {method.name}(", f"async def {method.name}(")
        )
        assert "->" in method.signature
    assert len(methods) >= 4
    send_signature = next(
        method.signature for method in methods if method.name == "send"
    )
    assert send_signature.endswith(f"-> {COMMUNICATION_MESSAGE_HANDLE_TYPE}")
    assert "text: str" in send_signature


class _FixedGatewaySetupPort:
    """A setup session port that answers every operation with one status.

    ``required_owner_private_root`` states the owning private root every setup
    operation must carry across the IM operation boundary.
    """

    def __init__(
        self,
        status: IMSetupSessionStatus,
        *,
        required_owner_private_root: Path,
    ) -> None:
        self._status = status
        self._required_owner_private_root = required_owner_private_root
        self._reserved_owner_private_root: Path | None = None

    def _checked(self, owner_private_root: Path | None) -> IMSetupSessionStatus:
        if owner_private_root != self._required_owner_private_root:
            raise AssertionError(
                "setup operation lost the owning private root; "
                f"expected={self._required_owner_private_root!r} "
                f"got={owner_private_root!r}"
            )
        return self._status

    async def reserve_setup_session(
        self,
        request: IMSetupSessionStartRequest,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        del request
        status = self._checked(owner_private_root)
        self._reserved_owner_private_root = owner_private_root
        return status

    async def start_setup_session(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        del session_id, lifecycle_operation_id
        del owner_private_root
        if self._reserved_owner_private_root != self._required_owner_private_root:
            raise AssertionError("setup start has no matching inert reservation")
        return self._status

    async def reserve_setup_refresh(
        self,
        session_id: str,
        owner: IMProfileOwner,
        *,
        owner_private_root: Path | None = None,
    ) -> IMSetupSessionStatus:
        del session_id, owner
        return self._checked(owner_private_root)

    async def start_setup_refresh(
        self,
        session_id: str,
        lifecycle_operation_id: OperationId,
    ) -> IMSetupSessionStatus:
        del session_id, lifecycle_operation_id
        return self._status

    def get_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        del session_id
        return self._status

    def cancel_gateway_session(self, session_id: str) -> IMSetupSessionStatus:
        del session_id
        return self._status

    async def cancel_gateway_session_and_wait(
        self, session_id: str
    ) -> IMSetupSessionStatus:
        del session_id
        return self._status


class _InertIMTransport:
    async def connect(self, profile: object) -> None:
        del profile

    async def disconnect(self, *, platform: str, name: str) -> dict[str, object]:
        return {"platform": platform, "name": name, "status": "disconnected"}


def _im_operations_over(
    status: IMSetupSessionStatus,
    *,
    owner_private_root: Path,
) -> CoordinatedIMOperationPort:
    return CoordinatedIMOperationPort(
        gateway_specs=NoGatewaySpecReads(),
        setup=_FixedGatewaySetupPort(
            status, required_owner_private_root=owner_private_root
        ),
        transport=_InertIMTransport(),
    )


async def _agent_visible_setup_state(
    status: IMSetupSessionStatus,
    *,
    owner_private_root: Path,
) -> JsonObject:
    """Open one session the Agent way, then read the state it projects.

    ``begin`` hands back a Handle rather than a state, so opening the session
    and reading its state are two calls. Opening still carries the owning
    private root across the IM operation boundary, which the fixed port
    above asserts.
    """

    operations = _im_operations_over(status, owner_private_root=owner_private_root)
    reserved = await operations.reserve_setup_session(
        IMSetupSessionStartRequest(
            platform=status.platform,
            name=status.name,
            owner=IMProfileOwner.context(ContextId("long-context")),
        ),
        owner_private_root=str(owner_private_root),
    )
    opened = await operations.start_setup_session(
        reserved.session_id,
        OperationId("im-setup-lifecycle-test"),
        owner_private_root=str(owner_private_root),
    )
    return im_setup_state_output(opened)


@pytest.mark.anyio
async def test_setup_artifacts_and_instructions_use_the_visible_tool_contract() -> None:
    status = IMSetupSessionStatus(
        session_id="feishu:main:token",
        platform="feishu",
        name="main",
        state=IMSetupSessionState.WAITING_FOR_SCAN,
        qr_content="https://example.com/qr",
        qr_artifact="/workdir/.perdura/setup/qr.svg",
        guide="scan_qr",
        message="Scan the QR code",
    )

    output = await _agent_visible_setup_state(
        status, owner_private_root=Path("/workdir/.perdura")
    )

    assert output["artifacts"] == {
        "qr_artifact": "/workdir/.perdura/setup/qr.svg",
        "qr_content": "https://example.com/qr",
    }
    assert output["guide"] == "scan_qr"


@pytest.mark.anyio
async def test_qr_content_only_setup_falls_back_to_text_without_claiming_an_image() -> (
    None
):
    status = IMSetupSessionStatus(
        session_id="feishu:main:token",
        platform="feishu",
        name="main",
        state=IMSetupSessionState.WAITING_FOR_SCAN,
        qr_content="https://example.com/qr",
        qr_artifact=None,
        guide="scan_qr",
        message="Scan the QR code",
    )

    output = await _agent_visible_setup_state(
        status, owner_private_root=Path("/workdir/.perdura")
    )

    artifacts = output["artifacts"]
    assert isinstance(artifacts, dict)
    assert artifacts == {"qr_content": status.qr_content}

    with_artifact = await _agent_visible_setup_state(
        status.model_copy(update={"qr_artifact": "/workdir/.perdura/setup/qr.svg"}),
        owner_private_root=Path("/workdir/.perdura"),
    )

    assert with_artifact["artifacts"] == {
        "qr_artifact": "/workdir/.perdura/setup/qr.svg",
        "qr_content": status.qr_content,
    }


@pytest.mark.anyio
async def test_agent_visible_success_needs_a_receipt_and_failure_has_none() -> None:
    acknowledged = _DeliveryRuntime(state=_context_state(), policy=_policy())
    rejected = _DeliveryRuntime(state=_context_state(), policy=_policy())
    resolver_ok = ProductionProviderDeliveryPortResolver(
        im=_CapturingIM(), email=_UnusedEmail(), gateway_specs=(_im_spec(_PLATFORM),)
    )
    resolver_bad = ProductionProviderDeliveryPortResolver(
        im=_CapturingIM(status=IMSendStatus.FAILED),
        email=_UnusedEmail(),
        gateway_specs=(_im_spec(_PLATFORM),),
    )

    for runtime, resolver in ((acknowledged, resolver_ok), (rejected, resolver_bad)):
        policy = runtime.policy
        await DurableDeliveryExecutor(
            runtime=runtime,
            providers=resolver,
            resources=ContextDeliveryResourceReader(runtime),
            prepare_delivery=_already_prepared,
            secret_resolvers=_unexpected_secret_resolution,
            delivery_policies=lambda name, *, state, target, policy=policy: policy,
        ).catch_up(_CONTEXT)

    success = acknowledged.state.delivery.require(_DELIVERY)
    failure = rejected.state.delivery.require(_DELIVERY)
    assert success.phase is DeliveryPhase.SUCCEEDED
    assert success.provider_receipt is not None
    assert success.provider_receipt.receipt_id == "provider-1"
    assert failure.phase is DeliveryPhase.ABANDONED
    assert failure.provider_receipt is None


@pytest.mark.anyio
async def test_committed_effect_survives_restart_without_resending() -> None:
    runtime = _DeliveryRuntime(state=_context_state(), policy=_policy())
    provider = _RecordingProvider()
    executor = DurableDeliveryExecutor(
        runtime=runtime,
        providers=lambda target: provider,
        resources=ContextDeliveryResourceReader(runtime),
        prepare_delivery=_already_prepared,
        secret_resolvers=_unexpected_secret_resolution,
        delivery_policies=lambda name, *, state, target: runtime.policy,
    )

    await executor.catch_up(_CONTEXT)
    committed_state = runtime.state

    restarted = _DeliveryRuntime(state=committed_state, policy=_policy())
    await DurableDeliveryExecutor(
        runtime=restarted,
        providers=lambda target: provider,
        resources=ContextDeliveryResourceReader(restarted),
        prepare_delivery=_already_prepared,
        secret_resolvers=_unexpected_secret_resolution,
        delivery_policies=lambda name, *, state, target: restarted.policy,
    ).catch_up(_CONTEXT)

    assert len(provider.requests) == 1
    assert restarted.commands == []
    assert restarted.state.delivery.require(_DELIVERY).phase is DeliveryPhase.SUCCEEDED
    assert restarted.state.delivery.require(_DELIVERY).provider_receipt is not None


@pytest.mark.anyio
async def test_dashboard_and_fixture_profiles_report_one_verified_delivery() -> None:
    resolver = ProductionProviderDeliveryPortResolver(
        im=_CapturingIM(),
        email=_UnusedEmail(),
        gateway_specs=(build_dashboard_im_spec(), _im_spec(_PLATFORM)),
    )
    dashboard_request = _provider_request(
        endpoint_id=dashboard_endpoint_id(str(_RUN)),
        target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider=DASHBOARD_PLATFORM,
            chat_id=str(_RUN),
            profile_id=None,
            profile_owner=None,
            binding=HostControlDeliveryBinding(),
        ),
    )
    fixture_request = _provider_request(endpoint_id=_session_endpoint())

    dashboard_outcome = await resolver(dashboard_request.provider_target).send(
        dashboard_request, idempotency_key="delivery-1:1"
    )
    fixture_outcome = await resolver(fixture_request.provider_target).send(
        fixture_request, idempotency_key="delivery-2:1"
    )

    assert isinstance(dashboard_outcome, AcknowledgedDeliveryOutcome)
    assert dashboard_outcome.receipt.receipt_id == str(_MESSAGE)
    assert isinstance(fixture_outcome, AcknowledgedDeliveryOutcome)
    assert fixture_outcome.receipt.receipt_id == "provider-1"


def _qr_setup_status(*, artifact: str | None) -> IMSetupSessionStatus:
    return IMSetupSessionStatus(
        session_id="feishu:main:token",
        platform="feishu",
        name="main",
        state=IMSetupSessionState.WAITING_FOR_SCAN,
        qr_content="https://example.com/qr",
        qr_artifact=artifact,
        guide="scan_qr",
        message="Scan the QR code",
    )


async def _post_run_local_qr(
    executor: RunOwnedOperationExecutor,
    qr_path: Path,
) -> JsonObject:
    result = await prepared_channel(
        executor,
        ChannelOperation.SEND.value,
        {
            "channel_id": str(operator_channel_id(_CONTEXT)),
            "text": "Scan this to finish connecting.",
            "files": [str(qr_path)],
        },
    )
    if not isinstance(result, dict):
        raise AssertionError(f"channel send returned {type(result).__name__}")
    return result


def _write_run_local_qr(workdir: Path) -> Path:
    qr_path = workdir / "feishu-login.svg"
    qr_path.write_bytes(b'<svg xmlns="http://www.w3.org/2000/svg"/>')
    return qr_path


@pytest.mark.anyio
async def test_run_local_qr_becomes_one_resource_while_content_only_falls_back(
    tmp_path: Path,
) -> None:
    access = NativeRunOperationBoundary(tmp_path)
    registrar = NativePublication(access)
    workdir = access.template.services.filesystem_projection.workdir
    workdir.mkdir(parents=True, exist_ok=True)
    qr_path = _write_run_local_qr(workdir)
    arguments = {
        "channel_id": str(operator_channel_id(_CONTEXT)),
        "text": "Scan this to finish connecting.",
        "files": [str(qr_path)],
    }
    recorded = access.executor(
        ChannelOperation.SEND.value, arguments, operation_id=OperationId("send-qr")
    )
    executor = replace(
        recorded,
        services=replace(
            recorded.services, submission_files=registrar, resources=registrar
        ),
    )

    result = await _post_run_local_qr(executor, qr_path)

    assert len(access.state.resources.records) == 1
    registration = access.state.resources.records[0]
    assert registration.media_type == MediaType("image/svg+xml")
    resource_id = registration.resource_id
    assert result["files"] == [
        str(
            attachment_absolute_path(
                executor.services.filesystem_projection.shared_root,
                str(resource_id),
                qr_path.name,
            )
        )
    ]
    posted = access.state.communication.posted_message(MessageId(result["message_id"]))
    (attachment,) = posted.attachments
    assert access.state.results.current() == ()
    assert attachment.name == qr_path.name
    assert attachment.resource_id == resource_id
    assert registrar.store.read(registration) == qr_path.read_bytes()

    content_only = await _agent_visible_setup_state(
        _qr_setup_status(artifact=None), owner_private_root=tmp_path / ".perdura"
    )

    artifacts = content_only["artifacts"]
    assert isinstance(artifacts, dict)
    assert artifacts == {"qr_content": "https://example.com/qr"}


@pytest.mark.anyio
async def test_replayed_setup_result_reuses_the_committed_resource_and_message(
    tmp_path: Path,
) -> None:
    async with native_active_run(tmp_path) as (opened, context_id, _, claim):
        isolated = NativeRunOperationBoundary(tmp_path / "isolated-ports")
        projection = isolated.template.services.filesystem_projection.model_copy(
            update={"context_id": context_id, "run_id": None}
        )
        projection.workdir.mkdir(parents=True, exist_ok=True)
        qr_path = _write_run_local_qr(projection.workdir)
        channel_id = operator_channel_id(context_id)
        arguments = {
            "channel_id": str(channel_id),
            "text": "Scan this to finish connecting.",
            "files": [str(qr_path)],
        }
        operation_id = OperationId("send-qr")
        origin = CodeRunOperationOrigin(claim_message_id=claim.claim_id)
        for name, payload in (
            (
                RECORD_SYSCALL_REQUEST,
                RecordSyscallRequest(
                    host_handle_source_operation_id=None,
                    context_id=context_id,
                    run_id=None,
                    operation_id=operation_id,
                    origin=origin,
                    request=SyscallRequest(
                        name=SyscallName(ChannelOperation.SEND.value),
                        result_authority=MessageAuthority.RUNTIME,
                        arguments=arguments,
                    ),
                    message_id=MessageId("qr-requested"),
                    occurred_at=OccurredAt(8),
                    deadline_at=None,
                ),
            ),
            (
                RECORD_SYSCALL_EXECUTION_STARTED,
                RecordSyscallExecutionStarted(
                    operation_id=operation_id,
                    message_id=MessageId("qr-executing"),
                    occurred_at=OccurredAt(9),
                ),
            ),
        ):
            await opened.commands.submit(
                context_id,
                Command(
                    command_id=CommandId(str(payload.message_id)),
                    name=name,
                    data=payload,
                ),
                deadline=actor_test_deadline(),
            )
        access = LocalContextExecutionAccess(
            instance_root=tmp_path,
            contexts=opened.contexts,
            commands=opened.commands,
            configurations=opened.configurations,
            coordinator=opened.coordinator,
            deadline=actor_test_deadline,
        )
        isolated.template = replace(
            isolated.template,
            services=replace(
                isolated.template.services, filesystem_projection=projection
            ),
        )
        executor = replace(
            isolated.template,
            context_id=context_id,
            origin_run_id=None,
            origin_step_id=None,
            operation_id=operation_id,
            operation_origin=origin,
            instance_root=tmp_path,
            contexts=opened.contexts,
            access=access,
            commands=opened.commands,
            coordinator=opened.coordinator,
            services=replace(
                isolated.template.services,
                submission_files=NativePublication(isolated),
                resources=ContextResourceServices(
                    tmp_path, opened.contexts, actor_test_deadline
                )(context_id),
            ),
        )

        first = await prepared_channel(executor, ChannelOperation.SEND.value, arguments)
        before_retry = await opened.contexts.snapshot(context_id)
        replayed = await prepared_channel(
            executor, ChannelOperation.SEND.value, arguments
        )
        after_retry = await opened.contexts.snapshot(context_id)

        assert first == replayed
        assert len(after_retry.resources.records) == 1
        posted = tuple(
            item
            for item in after_retry.communication.all_messages()
            if item.channel_id == channel_id
            and item.sender_endpoint_id == context_endpoint_id(context_id)
        )
        assert len(posted) == 1
        assert str(posted[0].message_id) == first["message_id"]
        assert after_retry == before_retry


pytestmark = pytest.mark.contract_family("runtime.execution")
