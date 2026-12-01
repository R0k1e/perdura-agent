"""Native Context facts use the existing single presentation registry."""

from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)


def test_native_catalog_closes_with_run_step_and_event_presentations() -> None:
    registry = MessageDefinitionRegistry()
    guides = MessageGuideContributionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=guides,
        additional_presentations=(),
    )
    registry.close()
    assert registry.is_closed
    assert registry.resolve_current(MESSAGE_POSTED).name == MESSAGE_POSTED
    assert registry.resolve_presentation(MESSAGE_POSTED)
    assert tuple(
        item.contribution.contributor_id for item in guides.resolve(MESSAGE_POSTED)
    ) == (
        "channel-route",
        "requester-instruction-reconcile",
    )
    for metadata_name in (CONTEXT_OPENED, CONTEXT_METADATA_CHANGED):
        assert guides.resolve(metadata_name) == ()
    assert registry.has_presentation(CONTEXT_METADATA_CHANGED)
    for name in (EVENT_FIRED, RUN_OPENING_BRIEF, STEP_REPORT):
        assert registry.has_presentation(name)
