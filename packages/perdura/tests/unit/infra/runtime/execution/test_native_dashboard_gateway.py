"""Native Dashboard transport component contracts; no Host startup."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from helpers.context_store import CONTEXT
from helpers.lived_context import open_lived_context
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
from perdura.app.provider_request import ProviderSendRequest
from perdura.infra.runtime.provider_delivery import (
    ProductionProviderDeliveryPortResolver,
)
from perdura.kernel.communication.channel_commands import (
    ADD_MEMBER,
    CREATE_CHANNEL,
    AddChannelMember,
    CreateChannel,
)
from perdura.kernel.communication.channel_reads import channel_messages
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.communication.message_commands import (
    POST_MESSAGE,
    PostCommunicationMessage,
)
from perdura.kernel.communication.messages import (
    DeliveryTargetKind,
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
from perdura.kernel.context.rows import ENDPOINT, MEMBERSHIP, MESSAGE, OPERATION
from perdura.kernel.execution.models import (
    AttemptOrdinal,
)
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.plugins.builtin.im.session_handle import (
    IMSessionHandle,
    build_dashboard_session_handle,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
)

_CONTEXT = CONTEXT


@asynccontextmanager
async def _dashboard_context(root) -> AsyncIterator:
    """A just opened Context and a Channel of it and its Dashboard."""

    held = await open_lived_context(root / "domain.db")
    channel_id = ChannelId("channel-dashboard")
    try:
        await held.happens(
            CREATE_CHANNEL,
            CreateChannel(
                channel=ChannelDefinition(
                    channel_id=channel_id, name=ChannelName("Dashboard")
                ),
                message_id=MessageId("test-channel-created"),
                occurred_at=OccurredAt(1),
            ),
        )
        for index, endpoint in enumerate(
            (context_endpoint_id(_CONTEXT), dashboard_endpoint_id(_CONTEXT))
        ):
            await held.happens(
                ADD_MEMBER,
                AddChannelMember(
                    channel_id=channel_id,
                    endpoint_id=endpoint,
                    message_id=MessageId(f"test-member:{index}"),
                    occurred_at=OccurredAt(2),
                ),
            )
        yield held
    finally:
        await held.close()


class _UnusedIM:
    def __init__(self) -> None:
        self.calls: list[object] = []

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
) -> ProviderSendRequest:
    return ProviderSendRequest(
        context_id=_CONTEXT,
        operation_id=OperationId("delivery-dashboard-1"),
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


@pytest.mark.anyio
async def test_dashboard_is_a_builtin_gateway_with_a_stable_provider_identity(
    tmp_path,
) -> None:
    channel_id = operator_channel_id(_CONTEXT)
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        endpoints = await held.store.read(lambda rows: rows.all(ENDPOINT))
        members = await held.store.read(lambda rows: rows.all(MEMBERSHIP))
    finally:
        await held.close()
    dashboard = next(
        item.endpoint
        for item in endpoints
        if item.endpoint.endpoint_id == dashboard_endpoint_id(str(_CONTEXT))
    )
    descriptor = dashboard.descriptor

    assert isinstance(descriptor, ImEndpointDescriptor)
    assert descriptor.platform == DASHBOARD_PLATFORM
    assert descriptor.connection == DASHBOARD_CONNECTION
    assert descriptor.session == str(_CONTEXT)
    assert str(dashboard.endpoint_id) == f"im:{DASHBOARD_PLATFORM}:default:{_CONTEXT}"
    assert any(
        (item.channel_id, item.endpoint_id) == (channel_id, dashboard.endpoint_id)
        for item in members
    )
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
    assert dashboard_port is not None


def _page(held, channel_id):
    return held.store.read(
        lambda rows: channel_messages(rows, channel_id, limit=10).messages
    )


@pytest.mark.anyio
async def test_dashboard_message_is_durable_before_projection_and_stays_queryable(
    tmp_path,
) -> None:
    async with _dashboard_context(tmp_path) as held:
        channel_id = ChannelId("channel-dashboard")
        await held.happens(
            POST_MESSAGE, _dashboard_post(channel_id, "message-durable-1", "first")
        )

        posted = await held.store.read(
            lambda rows: rows.get(MESSAGE, "message-durable-1")
        )
        assert posted.content == (
            TextMessageContent(kind=MessageContentKind.TEXT, text="first")
        )
        # Storing the Message is what shows it: nothing is left to send.
        assert await held.store.read(lambda rows: rows.all(OPERATION)) == ()

        first_page = await _page(held, channel_id)
        second_page = await _page(held, channel_id)
        assert tuple(item.message_id for item in first_page) == (
            MessageId("message-durable-1"),
        )
        assert first_page == second_page


@pytest.mark.anyio
async def test_reconnect_replay_merges_by_message_id_without_duplicate_rows(
    tmp_path,
) -> None:
    async with _dashboard_context(tmp_path) as held:
        channel_id = ChannelId("channel-dashboard")
        post = _dashboard_post(channel_id, "message-durable-1", "first")

        await held.happens(POST_MESSAGE, post)
        projected_live = await _page(held, channel_id)
        projected_replay = await _page(held, channel_id)
        merged = {item.message_id: item for item in projected_live}
        for item in projected_replay:
            merged[item.message_id] = item

        assert len(merged) == 1
        assert len(await _page(held, channel_id)) == 1
        with pytest.raises(ValueError, match="duplicate"):
            await held.happens(POST_MESSAGE, post)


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


def _dashboard_post(
    channel_id: ChannelId, message_id: str, text: str
) -> PostCommunicationMessage:
    return PostCommunicationMessage(
        origin=None,
        channel_id=channel_id,
        sender_endpoint_id=context_endpoint_id(_CONTEXT),
        content=TextMessageContent(kind=MessageContentKind.TEXT, text=text),
        attachments=(),
        message_id=MessageId(message_id),
        occurred_at=OccurredAt(6.0),
        reply_to=None,
    )
