"""Decide pending input wakes against the state at a scheduling boundary."""

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationState
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import MessageVisibilityContext
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.plugin.events import (
    EventActionKind,
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
)
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeRunSettlement,
    CodeRunStillRunning,
)
from perdura.kernel.context.metadata_commands import CONTEXT_METADATA_CHANGED
from perdura.kernel.context.received_message import CONTEXT_MESSAGE_RECEIVED
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.messaging.delivery_wake import wake_admits
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_DECODABLE_VERSIONS,
    decode_handle_ready,
    restates_a_settlement,
)
from perdura.kernel.run.suspend_deadline import (
    SUSPEND_DEADLINE_REACHED,
    SuspendDeadlineReached,
)
from perdura.kernel.run.wait_message_view import (
    context_wait_message_view,
    run_wait_message_view,
)
from perdura.primitive.identities import MessageId, RunId

_REOPENS_A_SETTLED_GOAL = frozenset(
    {
        MESSAGE_POSTED,
        CONTEXT_MESSAGE_RECEIVED,
        CONTEXT_METADATA_CHANGED,
        CODE_RUN_SETTLED,
    }
)
_ENDED_EXECUTION_PHASES = frozenset(
    {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED}
)


def message_reopens_settled_goal(name: MessageName) -> bool:
    return name in _REOPENS_A_SETTLED_GOAL


def settled_goal_holds_input(state: ContextState) -> bool:
    """Whether only a message or a goal revision can admit work now.

    A workspace, worker or child whose goal returned or failed keeps every
    other input, an event firing included, pending for the execution such a
    message, a goal revision or a retry admits. Personal's goal never settles.
    """

    return (
        state.record.goal_outcome is not None
        and state.record.layer is not AgentRole.PERSONAL
    )


def event_firings_held(state: ContextState) -> bool:
    """Whether an active Agent subscription's message firings wait for the person."""

    return settled_goal_holds_input(state) and any(
        record.status is EventSubscriptionStatus.ACTIVE
        and record.subscription.origin is EventSubscriptionOrigin.AGENT
        and record.subscription.action.kind is EventActionKind.MSG
        for record in state.events.subscriptions
    )


def context_input_wakes(
    state: ContextState,
    message_id: MessageId,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    run_id: RunId | None = None,
    readiness_operations: OperationState | None = None,
) -> bool:
    """One current-state decision for park, Step and Context execution admission.

    Arrival records audience and message facts only. Callers ask when deciding
    what runs next, including reconciliation after a Step stops or an idle
    Context receives input. No answer is retained in a delivery.
    """

    frame = state.inbox.frame(message_id)
    name = frame.meta.name
    if settled_goal_holds_input(state) and not message_reopens_settled_goal(name):
        return False
    if name == CODE_RUN_SETTLED:
        settlement = CodeRunSettlement.model_validate(frame.payload)
        if (
            not settlement.wakes
            or settlement.claim.goal_revision != state.code_runs.goal_revision.value
        ):
            return False
    if name == CODE_RUN_STILL_RUNNING:
        # A reminder about a CodeRun that has since settled says nothing new.
        reminder = CodeRunStillRunning.model_validate(frame.payload)
        claim = state.code_runs.running_claim(reminder.claim_id)
        if claim is None or claim.goal_revision != state.code_runs.goal_revision.value:
            return False
    if name == CONTEXT_MESSAGE_RECEIVED:
        received = next(
            item for item in state.conversation_inputs if item.message_id == message_id
        )
        return state.communication.posted_message(
            received.source_message_id
        ).sender_endpoint_id != context_endpoint_id(state.record.context_id)
    if name == SUSPEND_DEADLINE_REACHED:
        deadline = SuspendDeadlineReached.model_validate(frame.payload)
        current = state.runs[-1] if state.runs else None
        if not (
            current is not None
            and current.invocation.run_id == deadline.run_id
            and current.phase is RunPhase.WAITING
            and current.step_ids
            and current.step_ids[-1] == deadline.step_id
        ):
            return False
    if (
        name == HANDLE_READY
        and state.record.layer is not AgentRole.PERSONAL
        and frame.schema_version in HANDLE_READY_DECODABLE_VERSIONS
    ):
        # Personal hears every outcome of a workspace it opened: a restated
        # readiness wakes it as the first one did.
        ready = decode_handle_ready(frame.payload, schema_version=frame.schema_version)
        operations = (
            state.operations if readiness_operations is None else readiness_operations
        )
        if restates_a_settlement(ready, frame.meta.caused_by, operations) and (
            not state.runs or state.runs[-1].phase in _ENDED_EXECUTION_PHASES
        ):
            return False
    if not definitions.has_presentation(name):
        return True
    first = state.inbox.first_delivery(message_id)
    addressed_run_id = run_id if first is None else first.run_id
    _, message = frame.framed_message(definitions)
    return wake_admits(
        definitions.resolve_visibility(name).wake,
        message,
        MessageVisibilityContext(
            context_id=state.record.context_id,
            run_id=addressed_run_id,
            committed_state=state,
            wait_message_view=context_wait_message_view(state, definitions)
            if addressed_run_id is None
            else run_wait_message_view(state, addressed_run_id, definitions),
        ),
    )
