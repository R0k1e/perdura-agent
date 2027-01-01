"""The Schedule facts are internal to the Runtime."""

from helpers.context_definitions import context_message_registry
from perdura.kernel.context.scheduling.messages import (
    SCHEDULE_CANCELLED,
    SCHEDULE_FIRED,
    SCHEDULE_REGISTERED,
)


def test_schedule_messages_are_internal() -> None:
    registry = context_message_registry()

    for name in (SCHEDULE_REGISTERED, SCHEDULE_CANCELLED, SCHEDULE_FIRED):
        definition = registry.resolve_current(name)
        assert definition.name == name
        assert not hasattr(definition, "transform")
