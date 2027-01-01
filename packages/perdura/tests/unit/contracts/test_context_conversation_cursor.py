"""A resumable communication cursor is bound to its exact execution surface."""

import json
from base64 import urlsafe_b64encode

import pytest
from perdura.contracts.messaging.cursor import (
    MessageLogCursor,
    decode_message_log_checkpoint,
    encode_message_log_cursor,
)
from perdura.primitive.identities import (
    ChannelId,
    ContextId,
    InferenceAddress,
    LogPosition,
)


def test_scoped_cursor_preserves_event_checkpoint_and_rejects_other_owners():
    cursor = encode_message_log_cursor(
        LogPosition(7),
        context_id=ContextId("owner"),
        channel_id=ChannelId("conversation"),
        inference_id=InferenceAddress("execution"),
        event_index=1,
    )
    assert decode_message_log_checkpoint(
        cursor,
        context_id=ContextId("owner"),
        channel_id=ChannelId("conversation"),
        inference_id=InferenceAddress("execution"),
    ) == (LogPosition(7), 1)
    with pytest.raises(ValueError, match="another Context"):
        decode_message_log_checkpoint(cursor, context_id=ContextId("other"))
    with pytest.raises(ValueError, match="another Channel"):
        decode_message_log_checkpoint(cursor, channel_id=ChannelId("other"))
    with pytest.raises(ValueError, match="another Inference"):
        decode_message_log_checkpoint(cursor, inference_id=InferenceAddress("other"))


def test_retained_cursor_decodes_its_exact_historical_execution_scope():
    payload = {
        "position": 7,
        "context_id": "owner",
        "channel_id": "conversation",
        "run_id": "execution",
        "event_index": 1,
    }
    encoded = urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    cursor = MessageLogCursor(f"ml2.{encoded}")
    assert decode_message_log_checkpoint(
        cursor,
        context_id=ContextId("owner"),
        inference_id=InferenceAddress("execution"),
    ) == (LogPosition(7), 1)
    with pytest.raises(ValueError, match="another Inference"):
        decode_message_log_checkpoint(cursor, inference_id=InferenceAddress("foreign"))
