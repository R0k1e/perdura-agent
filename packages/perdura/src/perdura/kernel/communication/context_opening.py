"""Initial native communication facts committed with the Context opening."""

from hashlib import sha256

from perdura.primitive.identities import (
    ChannelId,
    ContextId,
)


def operator_channel_id(context_id: ContextId) -> ChannelId:
    return ChannelId(sha256(f"operator-channel\x00{context_id}".encode()).hexdigest())


def parent_context_channel_id(
    context_id: ContextId, parent_context_id: ContextId
) -> ChannelId:
    return ChannelId(
        sha256(
            f"parent-context-channel\x00{context_id}\x00{parent_context_id}".encode()
        ).hexdigest()
    )
