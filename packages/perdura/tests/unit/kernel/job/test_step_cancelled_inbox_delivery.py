"""A cancelled native Step consumes its reserved input and reaches no mailbox.

The native terminal fact is ``step.exit_recorded`` with a CANCELLED terminal.
Its reserved input is consumed unless the failure carries the explicit
runtime-interrupted/requeued disposition, and the terminal fact has no Run
delivery presentation.
"""

from __future__ import annotations

from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.conversation_lineage import (
    ConversationHead,
    ConversationLineage,
)
from perdura.kernel.context.definitions import context_message_definitions
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.presentation_catalog import (
    install_context_message_presentations,
)
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    CancellationMode,
    CancellationModeOrigin,
    CancellationReason,
    StepExecutionEvidence,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.messaging.definition_installation import (
    compose_effective_message_definition_registry,
)
from perdura.kernel.messaging.definition_registry import MessageDefinitionRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.inbox_models import (
    RunInboxDelivery,
    RunInboxFrame,
    RunInboxState,
)
from perdura.kernel.run.inbox_projection import project_run_inbox
from perdura.kernel.run.messages import (
    RUN_STARTED,
    STEP_EXIT_RECORDED,
    StepExitRecorded,
)
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    RuntimeComponentId,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("context-1")
_RUN_ID = RunId("run-1")
_STEP_ID = StepId("step-1")
_INPUT_MESSAGE_ID = MessageId("input-1")
_STEP_EXIT_MESSAGE_ID = MessageId("step-exit")
_SOURCE = RuntimeMessageSource(
    kind=MessageSourceKind.RUNTIME,
    content_authority=MessageAuthority.RUNTIME,
    component_id=RuntimeComponentId("test:fixture"),
)


def _definitions():
    registry = MessageDefinitionRegistry()
    for definition in context_message_definitions():
        registry.register(definition)
    install_context_message_presentations(
        registry=registry,
        guide_registry=MessageGuideContributionRegistry(),
        additional_presentations=(),
    )
    registry.close()
    definitions, _ = compose_effective_message_definition_registry(registry)
    return definitions


def _state(definitions) -> ContextState:
    record = ContextRecord(
        context_id=_CONTEXT_ID,
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        title="Context",
        instructions="Exercise native Run input settlement",
    )
    lineage = ContextLineage(nodes=(record,))
    input_frame = RunInboxFrame(
        message_id=_INPUT_MESSAGE_ID,
        schema_version=definitions.resolve_current(RUN_STARTED).schema_version,
        meta=MessageMeta(
            id=_INPUT_MESSAGE_ID,
            name=RUN_STARTED,
            source=_SOURCE,
            at=OccurredAt(1.0),
        ),
        payload={},
    )
    return ContextState(
        record=record,
        runs=(
            RunRecord(
                permission_goal_epoch=0,
                invocation=RunInvocation(
                    context_id=_CONTEXT_ID,
                    run_id=_RUN_ID,
                    operation_id=OperationId("run-invocation"),
                ),
                responsible_endpoint_id=context_endpoint_id(_CONTEXT_ID),
                driver=LlmDriverSpec(description="Test driver"),
                configuration=resolve_context(lineage),
                step_ids=(_STEP_ID,),
                attempt=AttemptOrdinal(1),
                phase=RunPhase.RUNNING,
                system_recovery_ceiling=3,
            ),
        ),
        steps=(
            StepProjection(
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                step_id=_STEP_ID,
                seq=StepSeq(0),
                attempt=AttemptOrdinal(1),
                started_message_id=MessageId("step-started"),
                started_at=OccurredAt(2.0),
                inbox_message_ids=(_INPUT_MESSAGE_ID,),
            ),
        ),
        conversation=ConversationLineage(
            head=ConversationHead(step_id=_STEP_ID, step_seq=StepSeq(0), run_id=_RUN_ID)
        ),
        inbox=RunInboxState(
            frames=(input_frame,),
            deliveries=(
                RunInboxDelivery(
                    run_id=_RUN_ID,
                    message_id=_INPUT_MESSAGE_ID,
                    position=LogPosition(1),
                    phase=RunInboxDeliveryPhase.RESERVED,
                    reserved_by_step_id=_STEP_ID,
                ),
            ),
        ),
    )


def _cancelled_step_exit() -> Message:
    return Message(
        meta=MessageMeta(
            id=_STEP_EXIT_MESSAGE_ID,
            name=STEP_EXIT_RECORDED,
            source=_SOURCE,
            at=OccurredAt(5.0),
        ),
        data=StepExitRecorded(
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            step_id=_STEP_ID,
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.CANCELLED,
                output=None,
                error=None,
                cancellation_reason=CancellationReason.USER_REQUESTED,
                cancellation_mode=CancellationMode.HARD,
                cancellation_mode_origin=CancellationModeOrigin.REQUESTED,
                execution=StepExecutionEvidence(
                    code_began=False,
                    outcome_unknown_operation_ids=(),
                ),
            ),
            execution=None,
            transition=RunContinue(),
            phase=RunPhase.RUNNING,
        ),
    )


def test_cancelled_step_settles_its_input_and_reaches_no_mailbox() -> None:
    definitions = _definitions()
    inbox = project_run_inbox(
        _state(definitions),
        position=LogPosition(5),
        schema_version=definitions.resolve_current(STEP_EXIT_RECORDED).schema_version,
        message=_cancelled_step_exit(),
        definitions=definitions,
    )

    reserved_input = next(
        delivery
        for delivery in inbox.deliveries
        if delivery.message_id == _INPUT_MESSAGE_ID
    )
    assert reserved_input.phase is RunInboxDeliveryPhase.CONSUMED, (
        "location=test_cancelled_step_settles_its_input "
        "cause=the hard-cancelled Step's reserved input was not settled as "
        f"consumed context=delivery={reserved_input!r}"
    )
    assert reserved_input.reserved_by_step_id is None

    cancelled_deliveries = [
        delivery
        for delivery in inbox.deliveries
        if delivery.message_id == _STEP_EXIT_MESSAGE_ID
    ]
    assert cancelled_deliveries == [], (
        "location=test_cancelled_step_settles_its_input "
        "cause=the cancelled Step's terminal fact created a delivery back to "
        f"its Run context=deliveries={inbox.deliveries!r}"
    )
