"""The Context catalog declares visibility only for facts that enter an inbox."""

from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import ProducingStepLane
from perdura.kernel.context.change import CONTEXT_CHANGED
from perdura.kernel.context.code_run_state import CODE_RUN_SETTLED
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.events.messages import EVENT_FIRED
from perdura.kernel.context.messages import CONTEXT_OPENED
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.visibility_catalog import (
    install_context_message_visibility,
)
from perdura.kernel.context.work.messages import (
    WORK_CANCELLED,
    WORK_COMPLETED,
    WORK_CREATED,
    WORK_STARTED,
)
from perdura.kernel.execution.observation_show_transform import OBSERVATION_SHOWN
from perdura.kernel.execution.opening_brief import RUN_OPENING_BRIEF
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.run.special_requests import RUN_COMPRESSION_REQUESTED


def _definitions():
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_visibility(
        registry=registry,
        additional_registrations=(),
    )
    registry.close()
    return registry


def test_work_facts_stay_canonical_without_a_visibility() -> None:
    definitions = _definitions()

    for name in (
        WORK_CREATED,
        WORK_STARTED,
        WORK_COMPLETED,
        WORK_CANCELLED,
    ):
        assert definitions.has_visibility(name) is False, name
        resolved = definitions.resolve_current(name)
        assert resolved.name == name


def test_context_run_step_and_code_facts_declare_their_visibility() -> None:
    definitions = _definitions()

    for name in (
        CONTEXT_CHANGED,
        CONTEXT_METADATA_CHANGED,
        MESSAGE_POSTED,
        EVENT_FIRED,
        RUN_OPENING_BRIEF,
        STEP_REPORT,
        CODE_RUN_SETTLED,
        RUN_COMPRESSION_REQUESTED,
        OBSERVATION_SHOWN,
    ):
        assert definitions.has_visibility(name) is True, name
    assert definitions.resolve_current(CONTEXT_OPENED).name == CONTEXT_OPENED
    assert definitions.has_visibility(CONTEXT_OPENED) is False


def test_a_step_report_keeps_the_lane_of_the_step_that_produced_it() -> None:
    lane = _definitions().resolve_visibility(STEP_REPORT).lane

    assert isinstance(lane, ProducingStepLane)
    assert lane.step_field == "step_id"
