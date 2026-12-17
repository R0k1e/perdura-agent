"""Work receipt evidence and attribution on one materialized Context cursor."""

from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import pairwise

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_owned_operations import EventOperation
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import CodeOperationOrigin
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.events import SpawnActionSpec, subscription_registration_key
from perdura.abi.tool.availability import AgentRole
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityAssociationAvailability,
    DashboardWorkActivityAssociations,
    DashboardWorkActivityItem,
    DashboardWorkActivityPlanAssociations,
    DashboardWorkActivityResultAssociations,
    DashboardWorkActivityStep,
    DashboardWorkActivityStepDetail,
    DashboardWorkActivityStepOutcome,
)
from perdura.contracts.dashboard.contexts import DashboardOriginatingRequestView
from perdura.contracts.dashboard.receipts import DashboardReceiptOutcome
from perdura.kernel.communication.models import (
    MessageAddressing,
    TextMessageContent,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.condition_failure import WorkWaitConditionFailed
from perdura.kernel.context.work.models import (
    WorkCancelled,
    WorkCompleted,
    WorkWaitDeadlineNoticed,
    WorkWaitRegistered,
    WorkWaitResolved,
    WorkWaitWithdrawn,
)
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.projections import StepProjection, StepProjectionFacts
from perdura.primitive.identities import (
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
    SubscriptionId,
    WorkItemId,
)

RECEIPT_VISIBLE_WORK_EVIDENCE = (
    WorkCompleted,
    WorkCancelled,
    WorkWaitRegistered,
    WorkWaitResolved,
    WorkWaitWithdrawn,
    WorkWaitDeadlineNoticed,
    WorkWaitConditionFailed,
)


async def opening_receipt_item(
    state: ContextState,
    *,
    opening_words: tuple[DashboardOriginatingRequestView, ...],
    opened_at: OccurredAt | None,
    goal_revised: bool,
    read_step: Callable[[StepId], Awaitable[StepProjectionFacts]] | None = None,
) -> WorkItemId | None:
    """A single opening item can carry the workspace's complete record."""
    person_opened = state.record.layer is AgentRole.WORKSPACE and (
        state.record.goal_signature.creator is None or bool(opening_words)
    )
    if len(state.work.items) != 1 or not person_opened or goal_revised:
        return None
    (item,) = state.work.items
    if not await _is_opening_work(state, item, opened_at, read_step):
        return None
    users = {
        binding.endpoint_id
        for binding in state.communication.endpoint_authority_bindings()
        if binding.authority is MessageAuthority.USER
    }
    if any(
        message.sender_endpoint_id in users
        and message.addressing is MessageAddressing.DIRECTED
        and isinstance(message.content, TextMessageContent)
        for message in state.communication.messages
    ):
        return None
    return item.work_item_id


async def _is_opening_work(
    state: ContextState,
    item: WorkItemRecord,
    opened_at: OccurredAt | None,
    read_step: Callable[[StepId], Awaitable[StepProjectionFacts]] | None,
) -> bool:
    if (
        opened_at is None
        or item.created_by_run_id is None
        or item.created_from_step_id is None
        or not state.runs
        or item.created_by_run_id != state.runs[0].invocation.run_id
    ):
        return False
    run = state.runs[0]
    invocation = run.invocation
    if (
        invocation.communication_origin is not None
        or invocation.recovery_of is not None
    ):
        return False
    if invocation.wake_message_id not in (
        None,
        state.record.opened_message_id,
        state.record.creation_message_id,
    ):
        return False
    if state.record.goal_outcome is not None and any(
        candidate.admitted_at is not None
        and candidate.admitted_at > state.record.goal_outcome.occurred_at
        for candidate in state.runs
    ):
        return False
    later = state.runs[1:]
    if not later:
        return True
    if read_step is not None:
        for candidate in later:
            for step_id in candidate.step_ids:
                if item.work_item_id in (await read_step(step_id)).work_item_ids:
                    break
            else:
                return False
        return True
    # Later runs enter the episode through the item's recorded Step scope.
    admitted_runs = {
        step.run_id for step in state.steps if item.work_item_id in step.work_item_ids
    }
    return all(candidate.invocation.run_id in admitted_runs for candidate in later)


def receipt_outcome(
    state: ContextState,
    item: WorkItemRecord,
    step: StepProjection | None,
    open_questions: int,
) -> DashboardReceiptOutcome:
    if item.phase is WorkPhase.COMPLETED:
        return DashboardReceiptOutcome.DELIVERED
    if item.phase is not WorkPhase.ACTIVE:
        return DashboardReceiptOutcome.NOT_FINISHED
    if open_questions:
        return DashboardReceiptOutcome.NEEDS_YOU
    if state.record.paused or state.record.lifecycle is not ContextLifecycle.OPEN:
        return DashboardReceiptOutcome.NOT_FINISHED
    run_id = item.created_by_run_id if step is None else step.run_id
    run = None if run_id is None else state.run(run_id)
    if run is not None and run.phase in {
        RunPhase.QUEUED,
        RunPhase.RUNNING,
        RunPhase.PAUSING,
    }:
        return DashboardReceiptOutcome.RUNNING
    if item.active_wait is not None or (
        run is not None and run.phase is RunPhase.WAITING
    ):
        return DashboardReceiptOutcome.WAITING
    return DashboardReceiptOutcome.NOT_FINISHED


@dataclass(frozen=True)
class ReceiptStepIndex:
    ordered: tuple[StepProjection, ...]
    times: tuple[OccurredAt, ...]
    wakers: tuple[MessageId | None, ...]
    wake_boundaries: tuple[int, ...]
    positions: dict[StepId, int]
    latest: StepProjection

    @classmethod
    def from_steps(
        cls, state: ContextState, steps: list[StepProjection]
    ) -> "ReceiptStepIndex":
        ordered = tuple(sorted(steps, key=lambda step: (step.started_at, step.seq)))
        wakers = tuple(
            state.run(step.run_id).invocation.wake_message_id for step in ordered
        )
        boundaries = [0]
        for left, right in pairwise(wakers):
            boundaries.append(boundaries[-1] + int(left != right))
        return cls(
            ordered=ordered,
            times=tuple(step.started_at for step in ordered),
            wakers=wakers,
            wake_boundaries=tuple(boundaries),
            positions={step.step_id: index for index, step in enumerate(ordered)},
            latest=steps[-1],
        )


def receipt_spawn_subscriptions(
    state: ContextState, item_id: WorkItemId
) -> frozenset[SubscriptionId]:
    subscriptions: set[SubscriptionId] = set()
    for step in state.steps:
        if step.work_item_ids != (item_id,):
            continue
        for operation in state.operations.originated_by_step(step.step_id):
            if operation.request.name != EventOperation.REGISTER:
                continue
            result = operation.result
            if result is None or not isinstance(result.value, dict):
                continue
            identity = result.value.get("subscription_id")
            if not isinstance(identity, str):
                continue
            record = state.events.get(SubscriptionId(identity))
            if record is not None and isinstance(
                record.subscription.action, SpawnActionSpec
            ):
                subscriptions.add(record.subscription.subscription_id)
    return frozenset(subscriptions)


async def read_receipt_spawn_subscriptions(
    state: ContextState,
    item_id: WorkItemId,
    read_operation: Callable[[OperationId], Awaitable[NativeOperationRecord | None]],
    read_step: Callable[[StepId], Awaitable[StepProjectionFacts]],
) -> frozenset[SubscriptionId]:
    """Resolve retained Spawn registrations and their Work scope by identity."""
    subscriptions: set[SubscriptionId] = set()
    for event in state.events.subscriptions:
        identity = event.subscription.subscription_id
        if not isinstance(event.subscription.action, SpawnActionSpec):
            continue
        key = subscription_registration_key(identity)
        if key is None:
            continue
        operation = await read_operation(OperationId(key))
        if (
            operation is None
            or operation.request.name != EventOperation.REGISTER
            or operation.result is None
            or not isinstance(operation.result.value, dict)
            or operation.result.value.get("subscription_id") != identity
        ):
            continue
        operations = (operation,)
        if isinstance(operation.origin, CodeOperationOrigin):
            parent = await read_operation(operation.origin.code_operation_id)
            if parent is None:
                raise LookupError("Spawn registration Code operation is missing")
            operations = (parent, operation)
        step_id = NativeOperationState(operations=operations).origin_step_id(operation)
        if step_id is not None and (await read_step(step_id)).work_item_ids == (
            item_id,
        ):
            subscriptions.add(identity)
    return frozenset(subscriptions)


async def receipt_step_groups(
    facts: tuple[DashboardWorkActivityItem, ...],
    index: ReceiptStepIndex | None,
    position_of: Callable[[MessageId], Awaitable[LogPosition | None]],
) -> tuple[tuple[DashboardWorkActivityItem, ...], dict[MessageId, int]]:
    """Resolve one Step per interval between receipt facts."""
    if len(facts) < 2 or index is None:
        return facts, {}
    stop = next(
        (
            index.positions.get(fact.step_id)
            for fact in facts
            if isinstance(fact, DashboardWorkActivityStepOutcome)
        ),
        None,
    )
    groups: list[DashboardWorkActivityItem] = []
    counts: dict[MessageId, int] = {}
    start = 0
    for fact in facts:
        end = bisect_right(index.times, fact.recorded_at, lo=start)
        if start < end and index.times[end - 1] == fact.recorded_at:
            # Equal wall times still order by committed source position.
            before = bisect_left(index.times, fact.recorded_at, lo=start, hi=end)
            while before < end:
                source = await position_of(index.ordered[before].started_message_id)
                if source is None or source >= fact.source_seq:
                    break
                before += 1
            end = before
        first_index = start + int(stop == start)
        last_index = end - 1 - int(stop == end - 1)
        count = end - start - int(stop is not None and start <= stop < end)
        if count > 0 and groups:
            first = index.ordered[first_index]
            position = await position_of(first.started_message_id)
            if position is not None:
                wake = (
                    index.wakers[first_index]
                    if index.wake_boundaries[first_index]
                    == index.wake_boundaries[last_index]
                    else None
                )
                groups.append(
                    DashboardWorkActivityStep(
                        context_id=first.context_id,
                        message_id=first.started_message_id,
                        source_seq=position,
                        recorded_at=first.started_at,
                        run_id=first.run_id,
                        step_id=first.step_id,
                        step_seq=int(first.seq),
                        run_wake_message_id=wake,
                        associations=DashboardWorkActivityAssociations(
                            plans=DashboardWorkActivityPlanAssociations(
                                availability=DashboardWorkActivityAssociationAvailability.UNAVAILABLE,
                                references=(),
                            ),
                            results=DashboardWorkActivityResultAssociations(
                                availability=DashboardWorkActivityAssociationAvailability.UNAVAILABLE,
                                references=(),
                            ),
                        ),
                        detail=DashboardWorkActivityStepDetail(
                            context_id=first.context_id,
                            run_id=first.run_id,
                            step_id=first.step_id,
                        ),
                    )
                )
                counts[first.started_message_id] = count
        groups.append(fact)
        start = end
    return tuple(groups), counts
