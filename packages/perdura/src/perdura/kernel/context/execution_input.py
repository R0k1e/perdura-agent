"""Carry deliverable Context input using the canonical mailbox consumption rule."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from perdura.abi.tool.handle_ready import ContextGoalIdentity
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.wake_decision import (
    context_input_wakes,
    message_reopens_settled_goal,
    settled_goal_holds_input,
)
from perdura.kernel.execution.step_report_body import STEP_REPORT
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.handle_ready import (
    HANDLE_READY,
    HANDLE_READY_DECODABLE_VERSIONS,
    decode_handle_ready,
)
from perdura.kernel.operation.records import NativeOperationState
from perdura.kernel.operation.result_read import operation_result_was_read
from perdura.kernel.run.inbox_models import RunInboxDelivery
from perdura.kernel.run.inbox_projection import (
    deliverable_among,
)
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OperationId,
    RunId,
)


def settled_goal_holds_all_pending_input(state: ContextState) -> bool:
    """Whether no pending inbox item or unassigned origin can reopen this goal."""
    return settled_goal_holds_input(state) and not (
        any(
            item.assigned_run_id is None
            and (
                item.channel_id is not None
                or message_reopens_settled_goal(
                    state.inbox.frame(item.message_id).meta.name
                )
            )
            for item in state.conversation_inputs
        )
        or any(
            message_reopens_settled_goal(state.inbox.frame(item.message_id).meta.name)
            for _, item in state.inbox.unread_first_deliveries()
        )
    )


def holds_input_to_judge(state: ContextState) -> bool:
    """Whether the state holds input whose wake is still to be decided.

    Deciding it reads history: which results the Agent's code already read,
    and which settlement a readiness restates. A Context holding none decides
    from current state. A Step's report is decided by the report alone, so
    the output a parking Step left unread, which every parked Run holds,
    does not ask for history.
    """

    return any(
        state.inbox.frame(item.message_id).meta.name != STEP_REPORT
        for _, item in state.inbox.unread_first_deliveries()
    ) or any(item.assigned_run_id is None for item in state.conversation_inputs)


@dataclass(frozen=True)
class WakeReadinessEvidence:
    already_read: frozenset[MessageId]
    operations: NativeOperationState


ReadReadinessOperations = Callable[
    [ContextId, LogPosition, frozenset[OperationId]],
    Awaitable[NativeOperationState],
]


async def prove_read_readiness(
    state: CurrentContextState,
    read_evidence: ReadReadinessOperations,
    read_child_operations: ReadReadinessOperations,
) -> WakeReadinessEvidence | None:
    """Bound the history needed for pending supported readiness notices."""
    if any(item.assigned_run_id is None for item in state.conversation_inputs):
        return None
    ordinary: dict[MessageId, OperationId] = {}
    child_operations: set[OperationId] = set()
    for _, item in state.inbox.unread_first_deliveries():
        frame = state.inbox.frame(item.message_id)
        if frame.meta.name == STEP_REPORT:
            continue
        if (
            frame.meta.name != HANDLE_READY
            or frame.schema_version not in HANDLE_READY_DECODABLE_VERSIONS
        ):
            return None
        ready = decode_handle_ready(frame.payload, schema_version=frame.schema_version)
        if isinstance(ready.identity, ContextGoalIdentity):
            child_operations.add(ready.operation_id)
        else:
            ordinary[item.message_id] = ready.operation_id
    if not ordinary and not child_operations:
        return None

    unresolved = frozenset(
        operation_id
        for operation_id in {*ordinary.values(), *child_operations}
        if not operation_result_was_read(
            state.current_operations, operation_id=str(operation_id)
        )
    )
    read_records = (
        await read_evidence(state.record.context_id, state.log_position, unresolved)
        if unresolved
        else NativeOperationState()
    )
    if any(
        operation_id in unresolved
        and not operation_result_was_read(read_records, operation_id=str(operation_id))
        for operation_id in ordinary.values()
    ):
        return None

    current = state.current_operations
    missing_children = frozenset(
        operation_id
        for operation_id in child_operations
        if current.get(operation_id) is None
    )
    children = (
        await read_child_operations(
            state.record.context_id, state.log_position, missing_children
        )
        if missing_children
        else NativeOperationState()
    )
    if any(children.get(operation_id) is None for operation_id in missing_children):
        return None

    operations = {
        operation.operation_id: operation
        for record_set in (children, read_records, current)
        for operation in record_set.operations
    }
    return WakeReadinessEvidence(
        already_read=frozenset(ordinary),
        operations=NativeOperationState(operations=tuple(operations.values())),
    )


def pending_context_event_origins(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[ContextConversationInput, ...]:
    """Event inputs still waiting to admit their one receiving execution."""
    triggered = {run.invocation.wake_message_id for run in state.runs}
    return tuple(
        item
        for item in state.conversation_inputs
        if item.channel_id is None
        and item.assigned_run_id is None
        and item.message_id not in triggered
        and context_input_wakes(state, item.message_id, definitions)
    )


def pending_context_deliveries(
    state: ContextState, *, readiness: WakeReadinessEvidence | None = None
) -> tuple[RunInboxDelivery, ...]:
    """Read each pending Message through its first receiver's delivery rules.

    Only Messages no Run consumed are read, each once, however many Runs it
    was given to.
    """
    by_run: dict[RunId, list[tuple[int, RunInboxDelivery]]] = {}
    for position, item in state.inbox.unread_first_deliveries():
        if readiness is None or item.message_id not in readiness.already_read:
            by_run.setdefault(item.run_id, []).append((position, item))
    deliverable: list[tuple[int, RunInboxDelivery]] = []
    for run_id, positioned in by_run.items():
        kept = {
            id(item)
            for item in deliverable_among(
                state,
                state.run(run_id),
                tuple(item for _, item in positioned),
                readiness_operations=None
                if readiness is None
                else readiness.operations,
            )
        }
        deliverable.extend(entry for entry in positioned if id(entry[1]) in kept)
    return tuple(item for _, item in sorted(deliverable, key=lambda entry: entry[0]))


def pending_context_wake_deliveries(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    readiness: WakeReadinessEvidence | None = None,
) -> tuple[RunInboxDelivery, ...]:
    """Pending inputs whose arrival still admits an execution in current state."""

    return tuple(
        item
        for item in pending_context_deliveries(state, readiness=readiness)
        if context_input_wakes(
            state,
            item.message_id,
            definitions,
            run_id=item.run_id,
            readiness_operations=None if readiness is None else readiness.operations,
        )
    )


def carry_pending_input(state: ContextState, execution_id: RunId) -> ContextState:
    pending = {
        item.message_id: item
        for item in pending_context_deliveries(state)
        if (origin := state.conversation_input(item.message_id)) is None
        or origin.channel_id is None
    }
    for item in state.conversation_inputs:
        if item.channel_id is None and item.assigned_run_id is None:
            pending.setdefault(
                item.message_id,
                RunInboxDelivery(
                    run_id=execution_id,
                    message_id=item.message_id,
                    position=item.position,
                ),
            )
    if not pending:
        return state
    additions = tuple(
        RunInboxDelivery(
            run_id=execution_id,
            message_id=item.message_id,
            position=item.position,
        )
        for item in pending.values()
        if state.inbox.delivery_position(execution_id, item.message_id) is None
    )
    return state.model_copy(
        update={
            "conversation_inputs": tuple(
                item.model_copy(update={"assigned_run_id": execution_id})
                if item.channel_id is None and item.message_id in pending
                else item
                for item in state.conversation_inputs
            ),
            "inbox": state.inbox.with_deliveries_added(additions),
        }
    )


def release_ended_run_carries(state: ContextState, run_id: RunId) -> ContextState:
    """Drop the carried deliveries an ended execution never read.

    A Message nobody read keeps the delivery it arrived with; that one names
    its receiver and is what the next execution carries from. Every later
    delivery of it was a carry into an execution, which an ended one reads
    nothing from, so it is released when the execution ends. A delivery a Step
    of the execution listed stays with that Step's record, and so does every
    delivery of a Message a Channel shows.
    """

    if state.run(run_id).phase not in SETTLED_RUN_PHASES:
        return state
    inbox = state.inbox
    released: set[int] = set()
    listed: set[MessageId] | None = None
    for delivery in inbox.pending(run_id):
        positions = inbox.message_positions(delivery.message_id)
        at = inbox.delivery_position(run_id, delivery.message_id)
        if at is None or positions[0][0] == at:
            continue
        origin = state.conversation_input(delivery.message_id)
        if origin is not None and origin.channel_id is not None:
            continue
        if listed is None:
            listed = {
                message_id
                for step in state.steps_of(run_id)
                for message_id in step.inbox_message_ids
            }
        if delivery.message_id not in listed:
            released.add(at)
    if not released:
        return state
    return state.model_copy(
        update={"inbox": inbox.with_deliveries_removed(frozenset(released))}
    )
