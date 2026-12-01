"""Native Dashboard transport component contracts; no Host startup."""

from __future__ import annotations

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.instance_state import build_empty_instance_state
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.plugin.email import EmailConnectionId, EmailOutboundMessage
from perdura.abi.plugin.endpoint import (
    DASHBOARD_CONNECTION,
    DASHBOARD_PLATFORM,
    context_endpoint_id,
    dashboard_endpoint_id,
)
from perdura.abi.plugin.gateway import (
    ResolvedMessageAttachment,
)
from perdura.abi.plugin.interaction import Interaction
from perdura.app.delivery_executor import (
    DeliveryProviderRequest,
)
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CREATE_CHANNEL,
    AddChannelMember,
    CreateChannel,
)
from perdura.kernel.communication.context_opening import (
    opening_communication_facts,
    operator_channel_id,
)
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    ENDPOINT_REGISTERED,
    DeliveryTargetKind,
    EndpointRegistered,
    HostControlDeliveryBinding,
    ImDeliveryTarget,
)
from perdura.kernel.communication.models import (
    ChannelDefinition,
    ChannelName,
    ImEndpointDescriptor,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.communication.queries import (
    messages_for_channel,
)
from perdura.kernel.communication.reducer import (
    CommunicationState,
    reduce_communication,
)
from perdura.kernel.delivery.commands import (
    AcknowledgedDeliveryOutcome,
    FailedDeliveryOutcome,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.kernel.messaging.command import Command
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.plugins.builtin.im.session_handle import (
    IMSessionHandle,
    build_dashboard_session_handle,
)
from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    DeliveryId,
    EndpointId,
    MessageId,
    OccurredAt,
)

_CONTEXT = ContextId("long-context")


async def _dashboard_boundary(root):
    boundary = NativeRunOperationBoundary(root)
    channel_id = ChannelId("channel-dashboard")
    await boundary.family.submit(
        Command(
            command_id=CommandId("create-test-channel"),
            name=CREATE_CHANNEL,
            data=CreateChannel(
                channel=ChannelDefinition(
                    channel_id=channel_id, name=ChannelName("Dashboard")
                ),
                message_id=MessageId("test-channel-created"),
                occurred_at=OccurredAt(1),
            ),
        )
    )
    for index, endpoint in enumerate(
        (context_endpoint_id(_CONTEXT), dashboard_endpoint_id(_CONTEXT))
    ):
        await boundary.family.submit(
            Command(
                command_id=CommandId(f"test-member:{index}"),
                name=ADD_MEMBER,
                data=AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=endpoint,
                    message_id=MessageId(f"test-member:{index}"),
                    occurred_at=OccurredAt(2),
                ),
            )
        )
    return boundary


class _UnusedIM:
    def __init__(self) -> None:
        self.calls: list[object] = []

    def supports_idempotency(self, provider: str) -> bool:
        del provider
        return False

    async def send_delivery(
        self,
        request: object,
        *,
        context_id: ContextId,
        expected_account: object,
        profile_id: object,
        profile_owner: object,
        endpoint_id: str,
        interaction: Interaction | None,
        request_message_id: str,
    ) -> object:
        del endpoint_id, interaction, request_message_id
        self.calls.append(request)
        raise AssertionError("dashboard delivery must not reach an IM provider")


class _UnusedEmail:
    def __init__(self) -> None:
        self.calls: list[object] = []

    async def send_delivery(
        self,
        *,
        connection_id: EmailConnectionId,
        message: EmailOutboundMessage,
        attachments: tuple[ResolvedMessageAttachment, ...],
    ) -> object:
        del connection_id, attachments
        self.calls.append(message)
        raise AssertionError("dashboard delivery must not reach an Email provider")


def _dashboard_request(
    *, message_id: str, endpoint_id: EndpointId
) -> DeliveryProviderRequest:
    return DeliveryProviderRequest(
        context_id=_CONTEXT,
        delivery_id=DeliveryId("delivery-dashboard-1"),
        message_id=MessageId(message_id),
        attempt=AttemptOrdinal(1),
        endpoint_id=endpoint_id,
        provider_target=ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider=DASHBOARD_PLATFORM,
            chat_id=str(_CONTEXT),
            profile_id=None,
            profile_owner=None,
            binding=HostControlDeliveryBinding(),
        ),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text="hello"),
        attachments=(),
    )


def test_dashboard_is_a_builtin_gateway_with_a_stable_provider_identity() -> None:
    channel_id = operator_channel_id(_CONTEXT)
    facts = opening_communication_facts(
        responsible=responsible_descriptor(_CONTEXT),
        parent_endpoint=None,
        opening_message_id=MessageId("context-opened"),
        occurred_at=OccurredAt(1),
        communication=CommunicationState(),
    )
    endpoints = tuple(
        EndpointRegistered.model_validate(fact.data).endpoint
        for fact in facts
        if fact.meta.name == ENDPOINT_REGISTERED
    )
    dashboard = next(
        endpoint
        for endpoint in endpoints
        if endpoint.endpoint_id == dashboard_endpoint_id(str(_CONTEXT))
    )
    descriptor = dashboard.descriptor

    assert isinstance(descriptor, ImEndpointDescriptor)
    assert descriptor.platform == DASHBOARD_PLATFORM
    assert descriptor.connection == DASHBOARD_CONNECTION
    assert descriptor.session == str(_CONTEXT)
    assert str(dashboard.endpoint_id) == f"im:{DASHBOARD_PLATFORM}:default:{_CONTEXT}"
    state = CommunicationState()
    for fact in facts:
        state = reduce_communication(state, fact)
    assert state.is_member(channel_id, dashboard.endpoint_id)
    spec = build_dashboard_im_spec()
    assert spec.platform == DASHBOARD_PLATFORM
    resolver = ProductionProviderDeliveryPortResolver(
        im=_UnusedIM(), email=_UnusedEmail(), gateway_specs=(spec,)
    )
    dashboard_port = resolver(
        ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider=DASHBOARD_PLATFORM,
            chat_id=str(_CONTEXT),
            profile_id=None,
            profile_owner=None,
            binding=HostControlDeliveryBinding(),
        )
    )
    assert dashboard_port.supports_idempotency is True


@pytest.mark.anyio
async def test_dashboard_shares_canonical_delivery_idempotency_and_receipts() -> None:
    resolver = ProductionProviderDeliveryPortResolver(
        im=_UnusedIM(),
        email=_UnusedEmail(),
        gateway_specs=(build_dashboard_im_spec(),),
    )
    request = _dashboard_request(
        message_id="message-1", endpoint_id=dashboard_endpoint_id(str(_CONTEXT))
    )
    port = resolver(request.provider_target)

    first = await port.send(request, idempotency_key="delivery-dashboard-1:1")
    replay = await port.send(request, idempotency_key="delivery-dashboard-1:1")
    rebind = await port.send(
        request.model_copy(update={"message_id": MessageId("message-2")}),
        idempotency_key="delivery-dashboard-1:1",
    )

    assert isinstance(first, AcknowledgedDeliveryOutcome)
    assert first.receipt.receipt_id == "message-1"
    assert replay == first
    assert isinstance(rebind, FailedDeliveryOutcome)
    assert port.supports_idempotency is True


@pytest.mark.anyio
async def test_dashboard_message_is_durable_before_projection_and_stays_queryable(
    tmp_path,
) -> None:
    runtime = await _dashboard_boundary(tmp_path)
    channel_id = ChannelId("channel-dashboard")
    command = _dashboard_post_command(channel_id, "message-durable-1", "first")

    await runtime.family.submit(command)

    communication = runtime.state.communication
    assert communication.posted_message(MessageId("message-durable-1")).content == (
        TextMessageContent(kind=MessageContentKind.TEXT, text="first")
    )
    deliveries = runtime.state.delivery.deliveries
    assert tuple(str(item.message_id) for item in deliveries) == ("message-durable-1",)
    resolver = ProductionProviderDeliveryPortResolver(
        im=_UnusedIM(),
        email=_UnusedEmail(),
        gateway_specs=(build_dashboard_im_spec(),),
    )
    outcome = await resolver(deliveries[0].provider_target).send(
        _dashboard_request(
            message_id="message-durable-1", endpoint_id=deliveries[0].endpoint_id
        ),
        idempotency_key="delivery-dashboard-1:1",
    )
    assert isinstance(outcome, AcknowledgedDeliveryOutcome)

    first_page = messages_for_channel(communication, channel_id, limit=10)
    second_page = messages_for_channel(communication, channel_id, limit=10)
    assert tuple(item.message_id for item in first_page.messages) == (
        MessageId("message-durable-1"),
    )
    assert first_page.messages == second_page.messages


@pytest.mark.anyio
async def test_reconnect_replay_merges_by_message_id_without_duplicate_rows(
    tmp_path,
) -> None:
    runtime = await _dashboard_boundary(tmp_path)
    channel_id = ChannelId("channel-dashboard")
    command = _dashboard_post_command(channel_id, "message-durable-1", "first")

    await runtime.family.submit(command)
    projected_live = messages_for_channel(
        runtime.state.communication, channel_id, limit=10
    )
    projected_replay = messages_for_channel(
        runtime.state.communication, channel_id, limit=10
    )
    merged = {item.message_id: item for item in projected_live.messages}
    for item in projected_replay.messages:
        merged[item.message_id] = item

    assert len(merged) == 1
    assert (
        len(
            messages_for_channel(
                runtime.state.communication, channel_id, limit=10
            ).messages
        )
        == 1
    )
    with pytest.raises(ValueError, match="duplicate"):
        await runtime.family.submit(command)


def test_dashboard_readiness_requires_no_credentials_profile_or_provider_query() -> (
    None
):
    im = _UnusedIM()
    email = _UnusedEmail()
    resolver = ProductionProviderDeliveryPortResolver(
        im=im, email=email, gateway_specs=(build_dashboard_im_spec(),)
    )
    empty_instance = build_empty_instance_state()

    port = resolver(
        ImDeliveryTarget(
            kind=DeliveryTargetKind.IM,
            provider=DASHBOARD_PLATFORM,
            chat_id=str(_CONTEXT),
            profile_id=None,
            profile_owner=None,
            binding=HostControlDeliveryBinding(),
        )
    )

    assert port.supports_idempotency is True
    assert empty_instance.gateways.profiles == ()
    assert empty_instance.gateways.sessions == ()


def test_every_supported_dashboard_session_handle_behaves_identically() -> None:
    library_handle = build_dashboard_session_handle(
        session_id=str(_CONTEXT),
        channel_id="channel-dashboard",
        owner_context_id=_CONTEXT,
    )
    runtime_handle = IMSessionHandle.model_validate(
        {
            "platform": DASHBOARD_PLATFORM,
            "name": DASHBOARD_CONNECTION,
            "session_id": str(_CONTEXT),
            "channel_id": "channel-dashboard",
            "owner_context_id": str(_CONTEXT),
            "status": "ready",
            "host_managed": True,
            "title": "Dashboard",
            "display_name": "Dashboard",
        }
    )

    identity_fields = IMSessionHandle.contract.identity_fields
    assert {
        field_name: getattr(library_handle, field_name)
        for field_name in identity_fields
    } == {
        field_name: getattr(runtime_handle, field_name)
        for field_name in identity_fields
    }
    assert (
        library_handle.platform,
        library_handle.name,
        library_handle.session_id,
    ) == (runtime_handle.platform, runtime_handle.name, runtime_handle.session_id)
    assert (
        library_handle.platform,
        library_handle.name,
        library_handle.session_id,
    ) == (
        DASHBOARD_PLATFORM,
        DASHBOARD_CONNECTION,
        str(_CONTEXT),
    )


def _dashboard_post_command(
    channel_id: ChannelId, message_id: str, text: str
) -> Command:
    return Command(
        command_id=CommandId(f"dashboard-post-{message_id}"),
        name=POST_MESSAGE,
        data=PostCommunicationMessage(
            origin=None,
            channel_id=channel_id,
            sender_endpoint_id=context_endpoint_id(_CONTEXT),
            content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
            attachments=(),
            message_id=MessageId(message_id),
            occurred_at=OccurredAt(6.0),
            reply_to=None,
        ),
    )
