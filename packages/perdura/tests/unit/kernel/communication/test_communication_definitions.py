import pytest
from perdura.abi.json import JsonObject
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.plugin.interaction_protocol import (
    ApprovalDecision,
    ApprovalResponse,
    InteractionIntent,
)
from perdura.kernel.communication.messages import MessagePosted
from perdura.kernel.communication.models import (
    InteractionResponseContent,
    MessageContentKind,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.primitive.identities import ChannelId, EndpointId, SchemaVersion
from pydantic import TypeAdapter


def test_current_communication_payload_round_trips_without_a_presentation() -> None:
    definitions = context_message_definitions()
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
    assert (
        posted.decode_payload(
            current.model_dump(mode="json"), from_version=posted.schema_version
        )
        == current
    )


def test_a_response_with_retired_approval_metadata_is_refused() -> None:
    definitions = context_message_definitions()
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
        posted.decode_payload(payload, from_version=posted.schema_version)


def test_another_message_revision_is_refused() -> None:
    definitions = context_message_definitions()
    posted = next(item for item in definitions if item.name == MESSAGE_POSTED)
    # Revision refusal precedes payload decoding, even for a well-formed current payload.
    for other in (posted.schema_version - 1, posted.schema_version + 1):
        with pytest.raises(ValueError):
            posted.decode_payload(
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
                from_version=SchemaVersion(other),
            )
