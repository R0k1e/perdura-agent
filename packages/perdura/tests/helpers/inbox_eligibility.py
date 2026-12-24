"""Whether one canonical Message would enter its Context's Inbox."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.context.conversation_projection import project_conversation_input
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import LogPosition, SchemaVersion


def message_is_inbox_eligible(
    state: ContextState,
    run: RunRecord,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    """Whether the Message becomes an Inbox input; no Run receives one any more."""

    del run
    projected = project_conversation_input(
        state,
        position=LogPosition(state.log_position + 1),
        message=message,
        definitions=definitions,
        schema_version=schema_version,
    )
    return projected.inbox.live(message.meta.id) is not None
