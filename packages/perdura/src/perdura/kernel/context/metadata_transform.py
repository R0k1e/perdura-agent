"""Admit an instructions revision once, as a mailbox item that wakes the Agent.

A title-only metadata fact stays internal. A fact that names
previous_instructions is the creator's revision of the Context's instructions;
the next prompt reads previous_instructions and instructions from the gist,
and later prompts do not.
"""

from perdura.abi.notice.message import Message, require_closed_frozen_model_instance
from perdura.abi.notice.message_visibility import (
    ContextBroadcastAudience,
    MessageVisibility,
    MessageVisibilityCondition,
    MessageVisibilityContext,
    WakeAlways,
)
from perdura.kernel.context.metadata_commands import ContextMetadataChanged


def _revision_fact(message: Message, *, location: str) -> ContextMetadataChanged | None:
    payload = require_closed_frozen_model_instance(
        message.data,
        model_type=ContextMetadataChanged,
        location=location,
    )
    if payload.previous_instructions is None:
        return None
    return payload


def _addresses_instructions_revision(
    message: Message,
    context: MessageVisibilityContext,
) -> bool:
    del context
    return _revision_fact(message, location="context.metadata.admit") is not None


CONTEXT_METADATA_CHANGED_VISIBILITY = MessageVisibility(
    audience=ContextBroadcastAudience(),
    admit=MessageVisibilityCondition(
        predicate=_addresses_instructions_revision,
        rule=(
            "Admits the Context when this fact names the previous instructions. A "
            "title-only metadata fact is display metadata and is not admitted."
        ),
    ),
    wake=WakeAlways(),
)


__all__ = [
    "CONTEXT_METADATA_CHANGED_VISIBILITY",
]
