"""A tool result reaches only the Run whose Step issued its operation.

The old fixture used two Tasks co-resident in one Job. A Context admits one
mutating Run at a time, so the native equivalent checks both sides of the
ownership boundary: the source Run receives its result, and a late result
owned by a completed Run does not leak into the next Run's inbox.
"""

from __future__ import annotations

from helpers.declared_waker_fixtures import (
    OTHER_RUN_ID,
    OTHER_STEP_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
    state_with_prior_run,
    tool_operation,
)
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.syscall import (
    OperationPhase,
    SyscallName,
    SyscallResult,
)
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_definition import MessageScope
from perdura.abi.notice.message_name import parse_message_name
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.wake_decision import context_input_wakes
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.inbox_projection import project_run_inbox
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    SchemaVersion,
)

_OWNER = PluginName("shell")
_OPERATION_ID = OperationId("operation-tool-result-owner")
_MESSAGE_ID = MessageId("message-tool-result-owner")
_TOOL_RESULT_NAME = parse_message_name(f"plugin.{_OWNER}.tool_result")
_RESULT_VALUE = {"stdout": "ok"}


def _definitions():
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    registry.register(
        build_plugin_tool_result_definition(_OWNER, scope=MessageScope.CONTEXT)
    )
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=(),
    )
    presentation = build_plugin_tool_result_presentation_registration(_OWNER)
    registry.register_presentation(
        presentation.target,
        presentation.presentation,
        owner=f"test.plugin.{_OWNER}",
        visibility=presentation.visibility,
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return definitions


def _message() -> Message:
    return Message(
        meta=MessageMeta(
            id=_MESSAGE_ID,
            name=_TOOL_RESULT_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id="test:tool-result-owner",
            ),
            at=OccurredAt(4.0),
        ),
        data=PluginToolResultPayload(
            operation_id=_OPERATION_ID,
            tool_name="shell.run",
            result=SyscallResult(value=_RESULT_VALUE),
        ),
    )


def _operation(*, run_id, step_id):
    return tool_operation(
        operation_id=str(_OPERATION_ID),
        tool_name="shell.run",
        run_id=run_id,
        step_id=step_id,
        phase=OperationPhase.SETTLED,
        result_value=_RESULT_VALUE,
        syscall_name=SyscallName("tool.outcome"),
    )


def _project(state, *, position: int = 20):
    return project_run_inbox(
        state,
        position=LogPosition(position),
        schema_version=SchemaVersion(1),
        message=_message(),
        definitions=_definitions(),
    )


def _result_deliveries(inbox) -> tuple[object, ...]:
    return tuple(
        delivery for delivery in inbox.deliveries if delivery.message_id == _MESSAGE_ID
    )


def test_a_tool_result_is_delivered_to_its_source_run_only() -> None:
    state = state_with_active_step().model_copy(
        update={
            "operations": OperationState(
                operations=(_operation(run_id=RUN_ID, step_id=STEP_ID),)
            )
        }
    )

    result = _project(state)
    deliveries = _result_deliveries(result)

    assert len(deliveries) == 1
    assert deliveries[0].run_id == RUN_ID
    assert deliveries[0].phase is RunInboxDeliveryPhase.PENDING
    assert (
        context_input_wakes(
            state.model_copy(update={"inbox": result}),
            deliveries[0].message_id,
            _definitions(),
            run_id=RUN_ID,
        )
        is False
    )


def test_a_late_result_for_a_previous_run_does_not_reach_the_next_run() -> None:
    state = state_with_prior_run().model_copy(
        update={
            "operations": OperationState(
                operations=(_operation(run_id=OTHER_RUN_ID, step_id=OTHER_STEP_ID),)
            )
        }
    )

    result = _project(state)
    (delivery,) = _result_deliveries(result)
    assert delivery.run_id == OTHER_RUN_ID
    assert delivery.phase is RunInboxDeliveryPhase.PENDING
    assert (
        context_input_wakes(
            state.model_copy(update={"inbox": result}),
            delivery.message_id,
            _definitions(),
            run_id=OTHER_RUN_ID,
        )
        is False
    )
