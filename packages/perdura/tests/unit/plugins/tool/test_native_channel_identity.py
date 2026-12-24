"""Native Channel capabilities retain exact Context identity on reconstruction."""

import pytest
from perdura.abi.plugin.channel import AgentChannelMessageView
from perdura.abi.tool.visible_handles import (
    ChannelHandle,
    channel_message_shape_docs,
)
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.plugins.builtin.email.tool import EmailHandle, EmailMessageHandle
from perdura.plugins.builtin.im.im import IMConfiguredProfileHandle
from perdura.plugins.builtin.im.session_handle import IMSessionHandle
from perdura.primitive.identities import ContextId, EmailConnectionId
from pydantic import ValidationError
from tests.helpers.handle_classes import hold_handle_class


def test_channel_capability_requires_its_actual_context_and_retains_reply_anchor():
    handle = ChannelHandle(
        channel_id="parent-conversation",
        owner_context_id=ContextId("owner"),
        reply_to_message_id="message",
    )
    assert handle.identity_data() == {
        "channel_id": "parent-conversation",
        "owner_context_id": "owner",
        "reply_to_message_id": "message",
        "person_present": False,
    }
    restored = ChannelHandle.model_validate(handle.identity_data())
    assert restored.identity_data() == handle.identity_data()
    with pytest.raises(ValidationError):
        ChannelHandle.model_validate({"channel_id": "conversation"})


def test_channel_shape_projects_addressable_messages():
    shapes = {shape.name: shape for shape in channel_message_shape_docs()}
    projected_fields = {field.name for field in shapes["ChannelMessageDict"].fields}
    execution_evidence_fields = {
        "run_id",
        "run_inbox_deliveries",
        "inference_id",
        "inference_inbox_deliveries",
    }
    assert projected_fields == set(AgentChannelMessageView.model_fields)
    assert projected_fields & execution_evidence_fields == set()


def test_email_and_im_handles_retain_required_context_identity():
    owner = ContextId("owner")
    handles = (
        EmailHandle(
            connection_id=EmailConnectionId("email-connection"),
            name="mail",
            owner_context_id=owner,
        ),
        EmailMessageHandle(
            connection_id=EmailConnectionId("email-connection"),
            account_name="mail",
            imap_uid="1",
            owner_context_id=owner,
        ),
        IMSessionHandle(
            platform="telegram", name="chat", session_id="room", owner_context_id=owner
        ),
        IMConfiguredProfileHandle(
            platform="telegram", name="chat", owner_context_id=owner
        ),
    )
    for handle in handles:
        assert handle.identity_data()["owner_context_id"] == owner
        assert (
            type(handle).model_validate(handle.identity_data()).identity_data()
            == handle.identity_data()
        )
    assert "activate_for_context" in {
        method.name for method in IMConfiguredProfileHandle.contract.methods
    }


@pytest.mark.parametrize(
    ("stored_type", "person_present"),
    (
        ("ChannelReplyHandle", False),
        ("UserChannelHandle", True),
        ("UserChannelReplyHandle", True),
    ),
)
def test_a_stored_channel_handle_of_a_retired_type_decodes_with_its_flags(
    stored_type: str, person_present: bool
) -> None:
    registry = HandleClassRegistry()
    hold_handle_class(registry, ChannelHandle)
    decoded = registry.decode(
        stored_type,
        {
            "channel_id": "conversation",
            "owner_context_id": "owner",
            "reply_to_message_id": "message",
        },
    )
    assert type(decoded) is ChannelHandle
    assert decoded.person_present is person_present
    assert decoded.reply_to_message_id == "message"
