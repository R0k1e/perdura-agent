"""Carry deliverable Context input using the canonical mailbox consumption rule."""

from collections.abc import Awaitable, Callable

from perdura.abi.execution.run_inbox_delivery import RunInboxDeliveryPhase
from perdura.abi.tool.handle_ready import ContextGoalIdentity
from perdura.kernel.context.conversation import ContextConversationInput
from perdura.kernel.context.state import ContextState, CurrentContextState
from perdura.kernel.context.wake_decision import context_input_wakes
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


def _readiness_read_candidates(state: ContextState) -> dict[MessageId, OperationId]:
    """Only the case where every input requiring history is a result readiness."""
    if any(item.assigned_run_id is None for item in state.conversation_inputs):
        return {}
    candidates: dict[MessageId, OperationId] = {}
    for _, item in state.inbox.unread_first_deliveries():
        frame = state.inbox.frame(item.message_id)
        if frame.meta.name == STEP_REPORT:
            continue
        if (
            frame.meta.name != HANDLE_READY
            or frame.schema_version not in HANDLE_READY_DECODABLE_VERSIONS
        ):
            return {}
        ready = decode_handle_ready(frame.payload, schema_version=frame.schema_version)
        if isinstance(ready.identity, ContextGoalIdentity):
            # A reopened child's later outcome is not covered by a prior read.
            return {}
        candidates[item.message_id] = ready.operation_id
    return candidates


async def prove_read_readiness(
    state: CurrentContextState,
    read_evidence: Callable[
        [ContextId, LogPosition, frozenset[OperationId]],
        Awaitable[NativeOperationState],
    ],
) -> frozenset[MessageId]:
    """Prove that every readiness needing history can be skipped for wake."""
    candidates = _readiness_read_candidates(state)
    if not candidates:
        return frozenset()
    unresolved = frozenset(
        operation_id
        for operation_id in candidates.values()
        if not operation_result_was_read(
            state.current_operations, operation_id=str(operation_id)
        )
    )
    if unresolved:
        evidence = await read_evidence(
            state.record.context_id, state.log_position, unresolved
        )
        if not all(
            operation_result_was_read(evidence, operation_id=str(operation_id))
            for operation_id in unresolved
        ):
            return frozenset()
    return frozenset(candidates)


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
    state: ContextState, *, already_read: frozenset[MessageId] = frozenset()
) -> tuple[RunInboxDelivery, ...]:
    """Read each pending Message through its first receiver's delivery rules.

    Only Messages no Run consumed are read, each once, however many Runs it
    was given to.
    """
    by_run: dict[RunId, list[tuple[int, RunInboxDelivery]]] = {}
    for position, item in state.inbox.unread_first_deliveries():
        if item.message_id not in already_read:
            by_run.setdefault(item.run_id, []).append((position, item))
    deliverable: list[tuple[int, RunInboxDelivery]] = []
    for run_id, positioned in by_run.items():
        kept = {
            id(item)
            for item in deliverable_among(
                state, state.run(run_id), tuple(item for _, item in positioned)
            )
        }
        deliverable.extend(entry for entry in positioned if id(entry[1]) in kept)
    return tuple(item for _, item in sorted(deliverable, key=lambda entry: entry[0]))


def pending_context_wake_deliveries(
    state: ContextState,
    definitions: EffectiveMessageDefinitionRegistry,
    *,
    already_read: frozenset[MessageId] = frozenset(),
) -> tuple[RunInboxDelivery, ...]:
    """Pending inputs whose arrival still admits an execution in current state."""

    return tuple(
        item
        for item in pending_context_deliveries(state, already_read=already_read)
        if context_input_wakes(state, item.message_id, definitions, run_id=item.run_id)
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
    inbox = state.inbox
    handed_over: dict[int, RunInboxDelivery] = {}
    additions: list[RunInboxDelivery] = []
    for item in pending.values():
        if inbox.delivery_position(execution_id, item.message_id) is not None:
            continue
        carried = RunInboxDelivery(
            run_id=execution_id,
            message_id=item.message_id,
            position=item.position,
        )
        unread_at = _unread_by_ended_run(state, item)
        if unread_at is None:
            additions.append(carried)
        else:
            handed_over[unread_at] = carried
    return state.model_copy(
        update={
            "conversation_inputs": tuple(
                item.model_copy(update={"assigned_run_id": execution_id})
                if item.channel_id is None and item.message_id in pending
                else item
                for item in state.conversation_inputs
            ),
            "inbox": inbox.with_deliveries_handed_over(handed_over, tuple(additions)),
        }
    )


def _unread_by_ended_run(state: ContextState, item: RunInboxDelivery) -> int | None:
    """Where an ended Run holds a carried delivery it never read, for a new Run.

    A Message's first delivery stays where it arrived: its Run is the
    receiver every wake and deliverability rule reads the Message through.
    Each later delivery was carried into an execution; an ended one reads
    nothing more, so it moves to the next execution the input is carried
    into rather than staying beside another. However many executions end
    before one reads a Message, it keeps its first delivery and one carried
    pending delivery. A delivery a Step of its Run listed as input stays
    where it is, with that Step's record.
    """

    carried = state.inbox.message_positions(item.message_id)[1:]
    return next(
        (
            position
            for position, delivery in reversed(carried)
            if delivery.phase is RunInboxDeliveryPhase.PENDING
            and state.run(delivery.run_id).phase in SETTLED_RUN_PHASES
            and not any(
                item.message_id in step.inbox_message_ids
                for step in state.steps_of(delivery.run_id)
            )
        ),
        None,
    )
