"""Drive one Context's wakes through a real ContextActor on SQLite.

The commands are the ones the Host submits: a timer event fires, the wake it
causes is admitted as a native Inference, and the Inference either reads its
input and replies or fails before reading anything.
"""

from perdura.kernel.context.definitions import (
    context_message_definitions,
)
from perdura.kernel.context.visibility_catalog import (
    install_context_message_visibility,
)
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.primitive.identities import (
    ContextId,
)

CONTEXT_ID = ContextId("aging-personal")


def aging_definitions() -> EffectiveMessageDefinitionRegistry:
    """The Message definitions an aging Context's store is read with."""

    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_visibility(
        registry=registry,
        additional_registrations=(),
    )
    registry.close()
    return EffectiveMessageDefinitionRegistry(registry)
