"""Work receipt evidence and attribution on one materialized Context cursor."""

from bisect import bisect_left, bisect_right
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from itertools import pairwise

from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.availability import AgentRole
from perdura.app.code_run_fact import CodeRunFact
from perdura.contracts.dashboard.activity import (
    DashboardWorkActivityAssociationAvailability,
    DashboardWorkActivityAssociations,
    DashboardWorkActivityCodeRun,
    DashboardWorkActivityCodeRunDetail,
    DashboardWorkActivityCodeRunOutcome,
    DashboardWorkActivityItem,
    DashboardWorkActivityPlanAssociations,
    DashboardWorkActivityResultAssociations,
)
from perdura.contracts.dashboard.contexts import DashboardOriginatingRequestView
from perdura.contracts.dashboard.receipts import DashboardReceiptOutcome
from perdura.kernel.communication.models import (
    MessageAddressing,
    TextMessageContent,
)
from perdura.kernel.context.code_run_definitions import served_work_item_ids
from perdura.kernel.context.code_run_state import (
    InferencePhase,
    code_run_public_execution_id,
    inference_public_id,
    inference_turn_public_id,
)
from perdura.kernel.context.inference_reading import historical_runs
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkCancelled, WorkCompleted
from perdura.kernel.context.work.records import WorkItemRecord, WorkPhase
from perdura.kernel.legacy import runs as legacy_runs
from perdura.kernel.legacy import steps as legacy_steps
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.legacy.steps import StepProjectionFacts
from perdura.primitive.identities import (
    EndpointId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    RunId,
    StepId,
    WorkItemId,
)

_WORKING_PHASES = frozenset({RunPhase.QUEUED, RunPhase.RUNNING, RunPhase.PAUSING})
RECEIPT_VISIBLE_WORK_EVIDENCE = (WorkCompleted, WorkCancelled)


async def opening_receipt_item(
    state: ContextState,
    *,
    opening_words: tuple[DashboardOriginatingRequestView, ...],
    opened_at: OccurredAt | None,
    instructions_revised: bool,
    agent_opened: bool,
    read_step: Callable[[StepId], Awaitable[StepProjectionFacts]] | None = None,
    person_wrote: Callable[[frozenset[EndpointId]], Awaitable[bool]] | None = None,
) -> WorkItemId | None:
    """A single opening item can carry the workspace's complete record.

    `person_wrote` asks the store whether one of these Endpoints sent a
    directed text, for a current view; a complete state answers it itself.
    """
    person_opened = state.record.layer is AgentRole.WORKSPACE and (
        not agent_opened or bool(opening_words)
    )
    if len(state.work.items) != 1 or not person_opened or instructions_revised:
        return None
    (item,) = state.work.items
    if not await _is_opening_work(state, item, opened_at, read_step):
        return None
    users = {
        binding.endpoint_id
        for binding in state.communication.endpoint_authority_bindings()
        if binding.authority is MessageAuthority.USER
    }
    if (
        any(
            message.sender_endpoint_id in users
            and message.addressing is MessageAddressing.DIRECTED
            and isinstance(message.content, TextMessageContent)
            for message in state.communication.all_messages()
        )
        if person_wrote is None
        else await person_wrote(frozenset(users))
    ):
        return None
    return item.work_item_id


async def _is_opening_work(
    state: ContextState,
    item: WorkItemRecord,
    opened_at: OccurredAt | None,
    read_step: Callable[[StepId], Awaitable[StepProjectionFacts]] | None,
) -> bool:
    if opened_at is None or not (
        legacy_runs.retained_runs(state) or state.code_runs.admissions
    ):
        return False
    native = state.code_runs.admissions[0] if state.code_runs.admissions else None
    run = (
        legacy_runs.retained_runs(state)[0]
        if legacy_runs.retained_runs(state)
        else None
    )
    if (
        run is not None
        and native is not None
        and run.admitted_at is not None
        and run.admitted_at < native.admitted_at
    ):
        native = None
    if native is not None:
        first_id = inference_public_id(native.origin)
        wake_id = native.origin.input_message_id
        communication = native.communication_origin
        recovery = None
    elif run is not None:
        first_id = InferenceAddress(str(run.invocation.run_id))
        wake_id = run.invocation.wake_message_id
        communication = run.invocation.communication_origin
        recovery = run.invocation.recovery_of
    else:
        return False
    if item.created_by_run_id is None:
        created_by = next(
            (
                code_run_public_execution_id(record)
                for record in state.code_runs.records
                if item.work_item_id in served_work_item_ids(state, record)
            ),
            None,
        )
    else:
        created_by = InferenceAddress(str(item.created_by_run_id))
    if created_by != first_id:
        return False
    if communication is not None or recovery is not None:
        return False
    if wake_id not in (
        None,
        state.record.opened_message_id,
        state.record.creation_message_id,
    ):
        return False
    later = tuple(
        candidate
        for candidate in legacy_runs.retained_runs(state)
        if InferenceAddress(str(candidate.invocation.run_id)) != first_id
    )
    native_later = {
        inference_public_id(candidate.origin)
        for candidate in state.code_runs.admissions
        if inference_public_id(candidate.origin) != first_id
    }
    if not later and not native_later:
        return True
    served = {
        code_run_public_execution_id(record)
        for record in state.code_runs.records
        if item.work_item_id in served_work_item_ids(state, record)
    } | {
        inference_turn_public_id(turn)
        for turn in state.code_runs.turns
        if item.work_item_id in turn.work_item_ids
    }
    if not native_later <= served:
        return False
    if read_step is not None:
        for candidate in later:
            if InferenceAddress(str(candidate.invocation.run_id)) in served:
                continue
            for step_id in candidate.step_ids:
                if item.work_item_id in (await read_step(step_id)).work_item_ids:
                    break
            else:
                return False
        return True
    # Later Inferences join the episode by the work they are recorded to serve.
    admitted_runs = served | {
        InferenceAddress(str(step.run_id))
        for step in legacy_steps.retained_steps(state)
        if item.work_item_id in step.work_item_ids
    }
    return all(
        InferenceAddress(str(candidate.invocation.run_id)) in admitted_runs
        for candidate in later
    )


def receipt_outcome(
    state: ContextState,
    item: WorkItemRecord,
    latest: CodeRunFact | None,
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
    if latest is not None and latest.step is None:
        # An Inference ends while its CodeRuns run, and each one's end wakes
        # the next: the item is at work while either is open.
        working = (
            not latest.settled
            or state.code_runs.active_inference() is not None
            or any(run.phase in _WORKING_PHASES for run in historical_runs(state))
        )
        return (
            DashboardReceiptOutcome.RUNNING
            if working
            else DashboardReceiptOutcome.NOT_FINISHED
        )
    inference_id = (
        (
            None
            if item.created_by_run_id is None
            else InferenceAddress(str(item.created_by_run_id))
        )
        if latest is None
        else latest.inference_id
    )
    native = (
        None
        if inference_id is None
        else state.code_runs.inference_for_public_id(inference_id)
    )
    if native is not None and native.lifecycle is not None:
        return (
            DashboardReceiptOutcome.RUNNING
            if native.lifecycle.phase is InferencePhase.QUEUED
            else DashboardReceiptOutcome.NOT_FINISHED
        )
    run = None if inference_id is None else run_by_id(state, RunId(str(inference_id)))
    if run is not None and run.phase in _WORKING_PHASES:
        return DashboardReceiptOutcome.RUNNING
    if run is not None and run.phase is RunPhase.WAITING:
        return DashboardReceiptOutcome.WAITING
    return DashboardReceiptOutcome.NOT_FINISHED


def _wake_id(state: ContextState, inference_id: InferenceAddress) -> MessageId | None:
    native = state.code_runs.inference_for_public_id(inference_id)
    if native is not None:
        return native.origin.input_message_id
    return run_by_id(state, RunId(str(inference_id))).invocation.wake_message_id


@dataclass(frozen=True)
class ReceiptCodeRunIndex:
    ordered: tuple[CodeRunFact, ...]
    times: tuple[OccurredAt, ...]
    wakers: tuple[MessageId | None, ...]
    wake_boundaries: tuple[int, ...]
    positions: dict[str, int]
    latest: CodeRunFact

    @classmethod
    def from_facts(
        cls, state: ContextState, facts: list[CodeRunFact]
    ) -> "ReceiptCodeRunIndex":
        ordered = tuple(
            sorted(facts, key=lambda fact: (fact.submitted_at, fact.number))
        )
        wakers = tuple(
            None if fact.inference_id is None else _wake_id(state, fact.inference_id)
            for fact in ordered
        )
        boundaries = [0]
        for left, right in pairwise(wakers):
            boundaries.append(boundaries[-1] + int(left != right))
        return cls(
            ordered=ordered,
            times=tuple(fact.submitted_at for fact in ordered),
            wakers=wakers,
            wake_boundaries=tuple(boundaries),
            positions={
                str(fact.code_run_id): index for index, fact in enumerate(ordered)
            },
            latest=facts[-1],
        )


async def receipt_code_run_groups(
    facts: tuple[DashboardWorkActivityItem, ...],
    index: ReceiptCodeRunIndex | None,
    position_of: Callable[[MessageId], Awaitable[LogPosition | None]],
) -> tuple[tuple[DashboardWorkActivityItem, ...], dict[MessageId, int]]:
    """Resolve one CodeRun per interval between receipt facts."""
    if len(facts) < 2 or index is None:
        return facts, {}
    stop = next(
        (
            index.positions.get(str(fact.code_run_id))
            for fact in facts
            if isinstance(fact, DashboardWorkActivityCodeRunOutcome)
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
                source = await position_of(index.ordered[before].submitted_message_id)
                if source is None or source >= fact.source_seq:
                    break
                before += 1
            end = before
        first_index = start + int(stop == start)
        last_index = end - 1 - int(stop == end - 1)
        count = end - start - int(stop is not None and start <= stop < end)
        if count > 0 and groups:
            first = index.ordered[first_index]
            position = await position_of(first.submitted_message_id)
            if position is not None:
                wake = (
                    index.wakers[first_index]
                    if index.wake_boundaries[first_index]
                    == index.wake_boundaries[last_index]
                    else None
                )
                groups.append(
                    DashboardWorkActivityCodeRun(
                        context_id=first.context_id,
                        message_id=first.submitted_message_id,
                        source_seq=position,
                        recorded_at=first.submitted_at,
                        inference_id=first.inference_id,
                        code_run_id=first.code_run_id,
                        number=first.number,
                        origin=first.origin,
                        inference_wake_message_id=wake,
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
                        detail=DashboardWorkActivityCodeRunDetail(
                            context_id=first.context_id,
                            inference_id=first.inference_id,
                            code_run_id=first.code_run_id,
                        ),
                    )
                )
                counts[first.submitted_message_id] = count
        groups.append(fact)
        start = end
    return tuple(groups), counts
