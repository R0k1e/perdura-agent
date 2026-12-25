"""Shared deterministic communication command validation."""

from __future__ import annotations

from perdura.primitive.identities import (
    ChannelId,
    CommandId,
    ContextId,
    OperationId,
)


def activation_owned_message_command_id(
    context_id: ContextId,
    operation_id: OperationId,
    channel_id: ChannelId,
    identity: str,
) -> CommandId:
    """The canonical greeting identity of one native activation call."""
    if not identity.strip():
        raise ValueError("An owned Message needs a non-empty identity")
    return CommandId(
        f"activation-owned-message:{len(context_id)}:{context_id}:{len(operation_id)}:{operation_id}:{len(channel_id)}:{channel_id}:{identity}"
    )


def setup_person_greeting_identity(generation: int) -> str:
    return f"im-setup-person-verification:{generation}"
