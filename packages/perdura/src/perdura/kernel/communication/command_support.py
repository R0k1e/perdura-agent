"""Shared deterministic communication command validation."""

from __future__ import annotations

from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
)


def owned_message_command_id(
    context_id: ContextId,
    channel_id: ChannelId,
    identity: str,
) -> CommandId:
    """The identity of the one Message a Context posts in a Channel under a name."""
    if not identity.strip():
        raise ValueError("An owned Message needs a non-empty identity")
    return CommandId(
        f"owned-message:{len(context_id)}:{context_id}:{len(channel_id)}:{channel_id}:{identity}"
    )
