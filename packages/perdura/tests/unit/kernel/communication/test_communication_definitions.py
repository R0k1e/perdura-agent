import pytest
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import Message
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.kernel.communication.definitions import communication_message_definitions
from perdura.kernel.communication.messages import (
    MessagePosted,
    decode_message_posted,
)
from perdura.kernel.communication.models import (
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.primitive.identities import ChannelId, EndpointId, SchemaVersion
from pydantic import BaseModel, TypeAdapter


def _reduce(state: BaseModel, message: Message) -> BaseModel:
    del message
    return state


def test_current_communication_payload_round_trips_without_a_presentation() -> None:
    definitions = communication_message_definitions(_reduce, scope=MessageScope.CONTEXT)
    posted = next(
        definition for definition in definitions if definition.name == MESSAGE_POSTED
    )

    current = MessagePosted(
        channel_id=ChannelId("channel-current"),
        sender_endpoint_id=EndpointId("im:dashboard:default:context-current"),
        content=InteractionResponseContent(
            kind=MessageContentKind.INTERACTION_RESPONSE,
            response=ApprovalResponse(
                intent=InteractionIntent.APPROVAL, decision=ApprovalDecision.APPROVE
            ),
        ),
        attachments=(),
        origin=None,
    )
    decoded = decode_message_posted(
        current.model_dump(mode="json"), schema_version=posted.schema_version
    )
    assert decoded == current
    assert (
        posted.decode_payload(
            decoded.model_dump(mode="json"), from_version=posted.schema_version
        )
        == current
    )


def test_a_response_with_retired_approval_metadata_is_refused() -> None:
    definitions = communication_message_definitions(_reduce, scope=MessageScope.CONTEXT)
    posted = next(item for item in definitions if item.name == MESSAGE_POSTED)
    payload = TypeAdapter(JsonObject).validate_python(
        {
            "addressing": "directed",
            "attachments": [],
            "channel_id": "channel-current",
            "content": {
                "file_selection": None,
                "kind": "interaction_response",
                "response": {
                    "comment": "",
                    "decision": "approve",
                    "intent": "approval",
                },
            },
            "origin": None,
            "sender_endpoint_id": "im:dashboard:default:context-current",
        }
    )
    with pytest.raises(ValueError):
        decode_message_posted(payload, schema_version=posted.schema_version)


def test_another_message_revision_is_refused() -> None:
    definitions = communication_message_definitions(_reduce, scope=MessageScope.CONTEXT)
    posted = next(item for item in definitions if item.name == MESSAGE_POSTED)
    # Revision refusal precedes payload decoding, even for a well-formed current payload.
    for other in (posted.schema_version - 1, posted.schema_version + 1):
        with pytest.raises(ValueError):
            decode_message_posted(
                {
                    "addressing": "directed",
                    "attachments": [],
                    "channel_id": "channel-1",
                    "content": {
                        "kind": "interaction_response",
                        "response": {
                            "comment": "",
                            "decision": "approve",
                            "intent": "approval",
                        },
                    },
                    "origin": None,
                    "sender_endpoint_id": "im:dashboard:default:context-1",
                },
                schema_version=SchemaVersion(other),
            )
