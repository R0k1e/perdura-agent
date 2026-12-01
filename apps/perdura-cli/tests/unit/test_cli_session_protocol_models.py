from __future__ import annotations

import json

import pytest
from perdura.abi.plugin.channel import ChannelSenderIdentity, ChannelTextMessageData
from perdura.cli.session_protocol import (
    SESSION_INPUT_ADAPTER,
    MessageReceivedOutput,
    SessionAttachedOutput,
    SessionAttachInput,
    SessionInputKind,
    SessionStartedOutput,
    encode_session_output,
)
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    encode_message_log_cursor,
)
from perdura.contracts.public.channels.views import (
    AddressableChannelMessageMeta,
    ChannelEvent,
    ChannelEventKind,
    ChannelMessageView,
)
from perdura.primitive.identities import ChannelId, ContextId, LogPosition
from pydantic import ValidationError


def test_session_start_requires_explicit_run_execution_controls() -> None:
    with pytest.raises(ValidationError):
        SESSION_INPUT_ADAPTER.validate_python(
            {
                "kind": SessionInputKind.START,
                "request_id": "request-1",
                "task": "work",
                "spec": {},
            }
        )


def test_session_start_accepts_only_the_generic_local_im_profile_extension() -> None:
    request = SESSION_INPUT_ADAPTER.validate_python(
        {
            "kind": SessionInputKind.START,
            "request_id": "request-1",
            "task": "work",
            "spec": {"model_id": "test-model", "mcp_servers": []},
            "im_profile": {
                "platform": "telegram",
                "name": "main",
                "descriptor_path": "./telegram-profile.json",
            },
        }
    )

    assert request.im_profile is not None
    assert request.im_profile.platform == "telegram"
    assert request.im_profile.name == "main"


def test_session_start_does_not_strip_the_removed_email_profile_alias() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        SESSION_INPUT_ADAPTER.validate_python(
            {
                "kind": SessionInputKind.START,
                "request_id": "request-1",
                "task": "work",
                "spec": {
                    "model_id": "test-model",
                    "mcp_servers": [],
                    "email_profile": {"descriptor_path": "./email-profile.json"},
                },
            }
        )


def test_session_start_rejects_blank_local_im_profile_identity() -> None:
    with pytest.raises(ValidationError):
        SESSION_INPUT_ADAPTER.validate_python(
            {
                "kind": SessionInputKind.START,
                "request_id": "request-1",
                "task": "work",
                "spec": {"model_id": "test-model", "mcp_servers": []},
                "im_profile": {
                    "platform": " ",
                    "descriptor_path": "./telegram-profile.json",
                },
            }
        )


def test_session_protocol_rejects_unknown_kinds_and_fields() -> None:
    with pytest.raises(ValidationError):
        SESSION_INPUT_ADAPTER.validate_python(
            {"kind": "session.attach", "request_id": "request-1"}
        )
    with pytest.raises(ValidationError):
        SESSION_INPUT_ADAPTER.validate_python(
            {
                "kind": SessionInputKind.FINISH,
                "request_id": "request-1",
                "context_id": "ctx-1",
                "session_id": "forbidden",
            }
        )


def test_output_encoder_adds_one_top_level_monotonic_sequence() -> None:
    encoded = encode_session_output(
        SessionStartedOutput(
            request_id="request-1",
            context_id="ctx-1",
            channel_id="channel-1",
            cursor=MessageLogCursor("ml1.MA"),
        ),
        protocol_seq=7,
    )

    assert json.loads(encoded) == {
        "protocol_seq": 7,
        "kind": "session.started",
        "request_id": "request-1",
        "context_id": "ctx-1",
        "channel_id": "channel-1",
        "cursor": "ml1.MA",
    }


def test_session_attach_input_parses_with_and_without_after_cursor() -> None:
    cursor = encode_message_log_cursor(
        LogPosition(0), context_id=ContextId("ctx-1"), channel_id=ChannelId("channel-1")
    )
    bare = SESSION_INPUT_ADAPTER.validate_python(
        {
            "kind": SessionInputKind.ATTACH,
            "request_id": "request-1",
            "context_id": "ctx-1",
        }
    )
    assert isinstance(bare, SessionAttachInput)
    assert bare.context_id == "ctx-1"
    assert bare.after_cursor is None

    overridden = SESSION_INPUT_ADAPTER.validate_python(
        {
            "kind": SessionInputKind.ATTACH,
            "request_id": "request-2",
            "context_id": "ctx-1",
            "after_cursor": cursor,
        }
    )
    assert isinstance(overridden, SessionAttachInput)
    assert overridden.after_cursor == cursor


def test_session_attach_input_rejects_unknown_fields_and_missing_context_id() -> None:
    with pytest.raises(ValidationError):
        SESSION_INPUT_ADAPTER.validate_python(
            {
                "kind": SessionInputKind.ATTACH,
                "request_id": "request-1",
                "context_id": "ctx-1",
                "session_id": "forbidden",
            }
        )
    with pytest.raises(ValidationError):
        SESSION_INPUT_ADAPTER.validate_python(
            {
                "kind": SessionInputKind.ATTACH,
                "request_id": "request-1",
            }
        )


def test_session_attached_output_encodes_the_same_shape_as_session_started() -> None:
    encoded = encode_session_output(
        SessionAttachedOutput(
            request_id="request-1",
            context_id="ctx-1",
            channel_id="channel-1",
            cursor=MessageLogCursor("ml1.MA"),
        ),
        protocol_seq=3,
    )

    assert json.loads(encoded) == {
        "protocol_seq": 3,
        "kind": "session.attached",
        "request_id": "request-1",
        "context_id": "ctx-1",
        "channel_id": "channel-1",
        "cursor": "ml1.MA",
    }


def test_message_received_uses_event_cursor_as_the_only_cursor_authority() -> None:
    encoded = encode_session_output(
        MessageReceivedOutput(
            context_id="ctx-1",
            event=ChannelEvent(
                kind=ChannelEventKind.MESSAGE,
                data=ChannelMessageView(
                    message_id="message-1",
                    channel="channel-1",
                    meta=AddressableChannelMessageMeta(
                        name="communication.message_posted",
                        origin=None,
                        sender_endpoint_id="context:ctx-1",
                        sender_name="Context",
                        sender_is_user=False,
                        sender_identity=ChannelSenderIdentity(
                            endpoint_id="context:ctx-1",
                            endpoint_kind="context",
                            display_name="Context",
                            avatar_label="TA",
                        ),
                    ),
                    data=ChannelTextMessageData(text="ready"),
                    created_at=1.0,
                ),
                cursor=MessageLogCursor("ml1.MQ"),
            ).model_dump(mode="json"),
        ),
        protocol_seq=1,
    )

    payload = json.loads(encoded)
    assert payload["event"]["cursor"] == "ml1.MQ"

    with pytest.raises(ValidationError):
        MessageReceivedOutput(
            context_id="ctx-1",
            event=ChannelEvent(
                kind=ChannelEventKind.KEEPALIVE,
                cursor=MessageLogCursor("ml1.Mg"),
            ).model_dump(mode="json"),
        )
