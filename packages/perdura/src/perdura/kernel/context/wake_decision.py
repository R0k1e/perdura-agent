"""Decide pending input wakes against the state at a scheduling boundary."""

from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    OperationPhase,
    OperationState,
)
from perdura.abi.notice.message_transform import MESSAGE_POSTED
from perdura.abi.notice.message_visibility import MessageVisibilityContext
from perdura.abi.plugin.endpoint import context_endpoint_id
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.code_run_state import (
    CODE_RUN_SETTLED,
    CODE_RUN_STILL_RUNNING,
    CodeRunSettlement,
    CodeRunStillRunning,
)
from perdura.kernel.context.delegation import (
    AWAIT_WORK_COMPLETION,
    DELEGATION_SETTLED,
    DelegationSettled,
)
from perdura.kernel.context.events.source_failure import SOURCE_FAILURE_MESSAGE_NAMES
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
from perdura.kernel.run.final_failure import steps_ended
from perdura.primitive.identities import MessageId, RunId

_REOPENS_ENDED_STEPS = frozenset({MESSAGE_POSTED, CONTEXT_METADATA_CHANGED})
_ENDED_EXECUTION_PHASES = frozenset(
    {RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED}
)


def delegated_result_is_awaited(
    state: ContextState, settled: DelegationSettled
) -> bool:
    """Whether live code of this Agent awaits the delegated WorkItem now."""

    for operation in state.current_operations.operations:
        arguments = operation.request.arguments
        if (
            operation.request.name != AWAIT_WORK_COMPLETION
            or operation.phase
            not in {OperationPhase.REQUEST_COMMITTED, OperationPhase.EXECUTING}
            or not isinstance(origin := operation.origin, CodeRunOperationOrigin)
            or not isinstance(arguments, dict)
        ):
            continue
        active = state.code_runs.running_claim(origin.claim_message_id)
        if (
            active is not None
            and arguments.get("context_id") == settled.receiver_context_id
            and arguments.get("work_item_id") == settled.work_item_id
        ):
            return True
    return False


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

    claimed = state.conversation_input(message_id)
    if claimed is not None and claimed.claimed:
        # A coroutine, a subscription or the router took it before the model.
        return False
    frame = state.inbox.frame(message_id)
    name = frame.meta.name
    if (
        (claimed is None or name in SOURCE_FAILURE_MESSAGE_NAMES)
        and name not in _REOPENS_ENDED_STEPS
        and steps_ended(state)
    ):
        # A report of the ended Run's own calls, or of a source's health, is
        # read with the next input. A connection that keeps failing would
        # otherwise start a Run for every failure.
        return False
    if name == DELEGATION_SETTLED and delegated_result_is_awaited(
        state, DelegationSettled.model_validate(frame.payload)
    ):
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
        ),
    )
