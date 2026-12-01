"""The Context/Run catalog presents canonical progress at its native level."""

from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
    WORK_WAIT_DEADLINE_NOTICED,
    WORK_WAIT_RESOLVED,
)
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)


def _definitions():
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
    return registry, guides


def test_work_and_handle_facts_stay_canonical_without_individual_presentations() -> (
    None
):
    definitions, _guides = _definitions()

    for name in (
        WORK_CREATED,
        WORK_STARTED,
        WORK_COMPLETED,
        WORK_CANCELLED,
        WORK_WAIT_RESOLVED,
        WORK_WAIT_DEADLINE_NOTICED,
    ):
        assert definitions.has_presentation(name) is False, name
        resolved = definitions.resolve_current(name)
        assert resolved.name == name


def test_native_context_run_and_step_presentations_replace_scope_aggregates() -> None:
    definitions, guides = _definitions()

    for name in (
        CONTEXT_CHANGED,
        CONTEXT_METADATA_CHANGED,
        MESSAGE_POSTED,
        EVENT_FIRED,
        RUN_OPENING_BRIEF,
        STEP_REPORT,
    ):
        assert definitions.has_presentation(name) is True, name
    assert definitions.resolve_current(CONTEXT_OPENED).name == CONTEXT_OPENED
    assert definitions.has_presentation(CONTEXT_OPENED) is False
    for name in (CONTEXT_OPENED, CONTEXT_METADATA_CHANGED):
        assert guides.resolve(name) == ()
