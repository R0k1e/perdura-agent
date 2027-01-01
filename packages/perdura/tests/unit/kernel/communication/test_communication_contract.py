from __future__ import annotations

import pytest
from perdura.abi.plugin.endpoint import (
    EndpointKind,
    context_endpoint_id,
    im_session_endpoint_id,
)
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalRequest,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequest,
    PermissionRequirement,
)
from perdura.abi.tool.visible_handles import ChannelHandle
from perdura.kernel.communication.models import (
    ChannelDefinition,
    CommunicationEndpoint,
    ImEndpointDescriptor,
    InteractionRequestContent,
    InteractionResponseContent,
    MediaMessageContent,
    MessageContent,
    MessageContentKind,
    TextMessageContent,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    EndpointId,
    MessageId,
    RunId,
)
from pydantic import TypeAdapter, ValidationError


def test_communication_identities_are_distinct_static_types() -> None:
    assert EndpointId is not ChannelId
    assert EndpointId is not MessageId
    assert ChannelId is not MessageId
    assert ChannelHandle.contract.handle_type == "ChannelHandle"


def test_message_content_is_one_closed_discriminated_union() -> None:
    adapter = TypeAdapter(MessageContent)

    assert isinstance(
        adapter.validate_python({"kind": "text", "text": "hello"}), TextMessageContent
    )
    assert isinstance(
        adapter.validate_python(
            {"kind": "media", "caption": "chart", "media_type": "image/png"}
        ),
        MediaMessageContent,
    )
    assert isinstance(
        adapter.validate_python(
            {
                "kind": "interaction_response",
                "response": {
                    "intent": "approval",
                    "decision": "approve",
                },
            }
        ),
        InteractionResponseContent,
    )

    request = InteractionRequestContent(
        kind=MessageContentKind.INTERACTION_REQUEST,
        context_id=ContextId("context-1"),
        run_id=RunId("run-1"),
        request=ApprovalRequest(
            goal_epoch=0,
            intent=InteractionIntent.APPROVAL,
            permissions=(
                PermissionRequest(
                    requirements=(
                        PermissionRequirement(
                            object=ContextPermissionObject(
                                instance_id=LOCAL_INSTANCE_ID,
                                context_id=ContextId("context-1"),
                            ),
                            level=PermissionLevel.READ,
                        ),
                    ),
                    reason="Inspect the participating Context",
                ),
            ),
            title="Approve",
        ),
    )
    assert isinstance(
        adapter.validate_python(request.model_dump(mode="json")),
        InteractionRequestContent,
    )
    response = InteractionResponseContent(
        kind=MessageContentKind.INTERACTION_RESPONSE,
        response=ApprovalResponse(
            intent=InteractionIntent.APPROVAL,
            decision=ApprovalDecision.APPROVE,
        ),
    )
    assert request.request.intent is response.response.intent

    with pytest.raises(ValidationError):
        adapter.validate_python({"kind": "text", "text": "hello", "extra": True})


def test_typed_descriptors_round_trip_public_routing_fields() -> None:
    endpoint = ImEndpointDescriptor(
        kind=EndpointKind.IM,
        platform="feishu",
        connection="primary",
        session="chat-1",
        name="Primary",
        owner_context_id=ContextId("context-1"),
        profile_id=None,
        profile_owner=None,
    )
    channel = ChannelDefinition(
        channel_id=ChannelId("channel-1"),
        name="default",
    )

    assert ImEndpointDescriptor.model_validate(endpoint.model_dump()) == endpoint
    assert ChannelDefinition.model_validate(channel.model_dump()) == channel

    with pytest.raises(ValidationError, match="descriptor"):
        CommunicationEndpoint(
            endpoint_id=context_endpoint_id("context-1"),
            descriptor=endpoint,
        )

    assert (
        CommunicationEndpoint(
            endpoint_id=im_session_endpoint_id("feishu", "primary", "chat-1"),
            descriptor=endpoint,
        ).descriptor
        == endpoint
    )
