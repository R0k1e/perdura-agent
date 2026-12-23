"""Whether one canonical Message would enter a Run's inbox, for audience tests."""

from __future__ import annotations

from perdura.abi.notice.message import Message
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.inbox_projection import resolve_run_delivery
from perdura.kernel.run.models import RunRecord
from perdura.primitive.identities import SchemaVersion


def message_is_inbox_eligible(
    state: ContextState,
    run: RunRecord,
    schema_version: SchemaVersion,
    message: Message,
    definitions: EffectiveMessageDefinitionRegistry,
) -> bool:
    return (
        resolve_run_delivery(state, run, schema_version, message, definitions)
        is not None
    )
