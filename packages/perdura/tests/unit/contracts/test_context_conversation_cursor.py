"""A resumable communication cursor is bound to its exact execution surface."""

import pytest
from perdura.contracts.messaging.cursor import (
    decode_message_log_checkpoint,
    encode_message_log_cursor,
)
from perdura.primitive.identities import ChannelId, ContextId, LogPosition, RunId


def test_scoped_cursor_preserves_event_checkpoint_and_rejects_other_owners():
    cursor = encode_message_log_cursor(
        LogPosition(7),
        context_id=ContextId("owner"),
        channel_id=ChannelId("conversation"),
        run_id=RunId("execution"),
        event_index=1,
    )
    assert decode_message_log_checkpoint(
        cursor,
        context_id=ContextId("owner"),
        channel_id=ChannelId("conversation"),
        run_id=RunId("execution"),
    ) == (LogPosition(7), 1)
    with pytest.raises(ValueError, match="another Context"):
        decode_message_log_checkpoint(cursor, context_id=ContextId("other"))
    with pytest.raises(ValueError, match="another Channel"):
        decode_message_log_checkpoint(cursor, channel_id=ChannelId("other"))
    with pytest.raises(ValueError, match="another Run"):
        decode_message_log_checkpoint(cursor, run_id=RunId("other"))
