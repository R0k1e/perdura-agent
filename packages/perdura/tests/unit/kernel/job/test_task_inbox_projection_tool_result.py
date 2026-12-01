"""TOOL-RESULT-OWNER-002: an Operation no Run issued reaches no Run.

The recorded Context `OperationRecord` decides whether a result belongs to the
Run whose Step issued it. This file covers non-Run origins and a missing
record, which have no matching Run and produce no inbox delivery.
"""

from __future__ import annotations

import pytest
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    STEP_ID,
    state_with_active_step,
    tool_operation,
)
from perdura.abi.execution.syscall import (
    CodeOperationOrigin,
    EventOperationOrigin,
    OperationOrigin,
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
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
from perdura.abi.plugin.events import SubscriptionId
from perdura.abi.plugin.tool_result import (
    PluginToolResultPayload,
    build_plugin_tool_result_definition,
    build_plugin_tool_result_presentation_registration,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.operation.records import (
    NativeOperationRecord as OperationRecord,
)
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.inbox_projection import message_is_inbox_eligible
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    PluginName,
    RuntimeComponentId,
    SchemaVersion,
    StepId,
)

_OWNER = PluginName("shell")
_TOOL_RESULT_NAME = parse_message_name(f"plugin.{_OWNER}.tool_result")
_OPERATION_ID = OperationId("operation-1")
_PARENT_OPERATION_ID = OperationId("operation-parent")


def _definitions() -> EffectiveMessageDefinitionRegistry:
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    presentation_registry = MessageGuideContributionRegistry()
    install_context_message_presentations(
        registry=registry,
        guide_registry=presentation_registry,
        additional_presentations=(),
    )
    registry.register(
        build_plugin_tool_result_definition(_OWNER, scope=MessageScope.CONTEXT)
    )
    result_presentation = build_plugin_tool_result_presentation_registration(_OWNER)
    registry.register_presentation(
        result_presentation.target,
        result_presentation.presentation,
        owner=f"test.plugin.{_OWNER}",
        visibility=result_presentation.visibility,
    )
    registry.close()
    definitions, _installer = compose_effective_message_definition_registry(registry)
    return definitions


def _tool_result_message() -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("tool-result-1"),
            name=_TOOL_RESULT_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:fixture"),
            ),
            at=OccurredAt(2.0),
        ),
        data=PluginToolResultPayload(
            operation_id=_OPERATION_ID,
            tool_name="shell.run",
            result=SyscallResult(value={"stdout": "ok"}),
        ),
    )


def _operation(origin: OperationOrigin) -> OperationRecord:
    if origin == StepOperationOrigin(step_id=STEP_ID):
        return tool_operation(
            operation_id=str(_OPERATION_ID),
            tool_name="shell.run",
            run_id=RUN_ID,
            step_id=STEP_ID,
            phase=OperationPhase.SETTLED,
            result_value={"stdout": "ok"},
            syscall_name=SyscallName("tool.outcome"),
        )
    return OperationRecord(
        host_handle_source_operation_id=None,
        operation_id=_OPERATION_ID,
        context_id=CONTEXT_ID,
        run_id=RUN_ID if isinstance(origin, StepOperationOrigin) else None,
        origin=origin,
        request=SyscallRequest(
            name=SyscallName("tool.outcome"),
            result_authority=MessageAuthority.RUNTIME,
            arguments={},
        ),
        request_message_id=MessageId("syscall-requested-1"),
        deadline_at=OccurredAt(120.0),
        requested_at=OccurredAt(1.0),
        phase=OperationPhase.REQUEST_COMMITTED,
    )


def _state(operations: tuple[OperationRecord, ...]) -> ContextState:
    state = state_with_active_step()
    return state.model_copy(
        update={"operations": OperationState(operations=operations)}
    )


def _eligible(state: ContextState) -> bool:
    return message_is_inbox_eligible(
        state,
        state.run(RUN_ID),
        SchemaVersion(1),
        _tool_result_message(),
        _definitions(),
    )


def test_a_step_origin_reaches_the_run_that_owns_that_step() -> None:
    """The positive control the two refusals below are measured against."""

    state = _state((_operation(StepOperationOrigin(step_id=STEP_ID)),))

    assert _eligible(state) is True


def test_a_code_resource_origin_reaches_no_run() -> None:
    state = _state(
        (_operation(CodeOperationOrigin(code_operation_id=_PARENT_OPERATION_ID)),)
    )

    assert _eligible(state) is False


def test_an_event_action_origin_reaches_no_run() -> None:
    state = _state(
        (
            _operation(
                EventOperationOrigin(
                    subscription_id=SubscriptionId("subscription-1"),
                    fired_message_id=MessageId("event-fired-1"),
                )
            ),
        )
    )

    assert _eligible(state) is False


def test_a_tool_result_naming_no_recorded_operation_reaches_no_run() -> None:
    """State the outcome rather than raise: history and state disagree here."""

    assert _eligible(_state(())) is False


def test_a_recorded_origin_whose_step_is_absent_is_an_integrity_failure() -> None:
    """The one case that must not answer quietly.

    `syscall_origin_is_active` refuses to record an origin whose Step is not
    the Run's live one, and nothing removes a Step afterwards, so reaching
    this state means Context state lost a Step its own Operation names.
    Answering `False` would present that as an ordinary empty mailbox.
    """

    state = _state((_operation(StepOperationOrigin(step_id=StepId("step-absent"))),))

    with pytest.raises(ValueError, match="Step is absent"):
        _eligible(state)
