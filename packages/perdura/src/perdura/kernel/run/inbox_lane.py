"""Classify a Task's pending inbox deliveries into their derived Step lane.

``task_inbox_projection`` owns the per-Message visibility
decision. This module owns the separate question of which already-admitted pending
deliveries belong to which derived ``StepMode`` lane. It reads the same
registration declarations rather than a second name list.
Which Step is admitted next, and
therefore which pending deliveries can still wake the Task, is read from the
same lanes here.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol, assert_never

from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationState
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_visibility import (
    FixedLane,
    LanePolicy,
    ProducingStepLane,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkState
from perdura.kernel.execution.step_report import STEP_REPORT
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.inbox_models import RunInboxDelivery, RunInboxState
from perdura.kernel.run.inbox_projection import (
    deliverable_pending,
    deliverable_wake_message_ids,
)
from perdura.kernel.run.inbox_step_input import consume_message_deliveries
from perdura.kernel.run.models import RunRecord
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import LogPosition, MessageId, RunId, StepId


class InboxLaneState(Protocol):
    @property
    def inbox(self) -> RunInboxState: ...

    def step(self, step_id: StepId) -> StepProjection: ...

    # A lane is read over the deliveries a Task can still be given, and
    # whether a wait outcome is still one of them is a question about the
    # WorkItem it names.
    @property
    def work(self) -> WorkState: ...

    # Whether a readiness is still news is a question about the reads its
    # owner has made since.
    @property
    def operations(self) -> OperationState: ...


type PendingLaneClassifier = Callable[[InboxLaneState, RunId, MessageId], StepMode]
"""The Step lane one pending delivery of a Task belongs to."""


def pending_lane_from(
    definitions: EffectiveMessageDefinitionRegistry,
) -> PendingLaneClassifier:
    """The lane classifier each delivery's own registration declares."""

    def classify(
        state: InboxLaneState, run_id: RunId, message_id: MessageId
    ) -> StepMode:
        return classify_inbox_lane(state, run_id, message_id, definitions)

    return classify


def pending_inbox_ids(
    state: InboxLaneState,
    task: RunRecord,
) -> tuple[MessageId, ...]:
    return tuple(delivery.message_id for delivery in deliverable_pending(state, task))


def pending_inbox_ids_for_mode(
    state: InboxLaneState,
    task: RunRecord,
    mode: StepMode,
    pending_lane: PendingLaneClassifier,
) -> tuple[MessageId, ...]:
    """Return the pending delivery projection for one derived Step lane."""

    return tuple(
        delivery.message_id
        for delivery in _pending_in_lane(state, task, mode, pending_lane)
    )


def _pending_in_lane(
    state: InboxLaneState,
    task: RunRecord,
    mode: StepMode,
    pending_lane: PendingLaneClassifier,
) -> tuple[RunInboxDelivery, ...]:
    return tuple(
        delivery
        for delivery in deliverable_pending(state, task)
        if pending_lane(state, task.invocation.run_id, delivery.message_id) is mode
    )


def _mode_is_demanded(
    state: InboxLaneState,
    task: RunRecord,
    mode: StepMode,
    pending_lane: PendingLaneClassifier,
) -> bool:
    """Whether anything pending in `mode`'s lane is work that demands a Step.

    A Step's own report is filed in its producing Step's lane, which is right --
    `ProducingStepLane` keeps a special Step's items out of the normal lane --
    but a report is that Step's *output*, never an input asking for another
    Step of the same mode. Reading it as one is a livelock: a maintenance Step
    that reaches a new Handle type is no longer silent, so it mints a completed
    report into the maintenance lane, which admits another maintenance Step,
    whose `return` `decide_record_step_exit` refuses -- minting a failed report
    into the same lane, without end.

    Filing and demanding are two questions of one field, and they agree for
    every other producing-lane item; they diverge only for the report, because
    only the report is a statement about the Step that just ended.
    """

    return any(
        state.inbox.frame(message_id).meta.name != STEP_REPORT
        for message_id in pending_inbox_ids_for_mode(state, task, mode, pending_lane)
    )


def step_mode_for_run(
    state: InboxLaneState,
    task: RunRecord,
    pending_lane: PendingLaneClassifier,
) -> StepMode:
    """The mode of the Step that would be admitted next for this Task."""

    if _mode_is_demanded(state, task, StepMode.COMPRESSION, pending_lane):
        return StepMode.COMPRESSION
    if _mode_is_demanded(state, task, StepMode.MAINTENANCE, pending_lane):
        return StepMode.MAINTENANCE
    return StepMode.NORMAL


def next_step_wake_message_ids(
    state: ContextState,
    task: RunRecord,
    pending_lane: PendingLaneClassifier,
    definitions: EffectiveMessageDefinitionRegistry,
) -> tuple[MessageId, ...]:
    """The wake-eligible deliveries the next admitted Step would receive.

    The one answer to "does a pending delivery wake this Task": a delivery in
    a lane no admitted Step reads would resume a Task into a Step that never
    receives it.
    """

    mode = step_mode_for_run(state, task, pending_lane)
    return tuple(
        message_id
        for message_id in deliverable_wake_message_ids(state, task, definitions)
        if pending_lane(state, task.invocation.run_id, message_id) is mode
    )


def settle_special_step_output(
    state: InboxLaneState,
    name: MessageName,
    message_id: MessageId,
    definitions: EffectiveMessageDefinitionRegistry,
) -> RunInboxState:
    """Settle on arrival what a special Step minted into its own lane.

    A compression or maintenance Step is one Step whatever its exit, and no
    later Step of its mode is admitted to read what it produced, so its report
    and receipts join the inbox already consumed: kept as history, pending in
    no lane.
    """

    if not definitions.has_presentation(name):
        return state.inbox
    lane = definitions.resolve_visibility(name).lane
    if not isinstance(lane, ProducingStepLane) or not state.inbox.deliveries_of_message(
        message_id
    ):
        return state.inbox
    if _resolve_lane(state, lane, message_id) is StepMode.NORMAL:
        return state.inbox
    return consume_message_deliveries(state.inbox, message_id)


def classify_inbox_lane(
    state: InboxLaneState,
    run_id: RunId,
    message_id: MessageId,
    definitions: EffectiveMessageDefinitionRegistry,
) -> StepMode:
    """Derive a delivery's lane from the declaration its registration states.

    ``task_id`` no longer guards a payload/delivery mismatch: an
    ``OwnTaskAudience`` is what created the delivery, so the mismatch the
    former raise reported cannot occur. It stays as the identity of the Task
    whose pending lane is being read.
    """

    del run_id
    frame = state.inbox.frame(message_id)
    _, message = frame.framed_message(definitions)
    lane = definitions.resolve_visibility(message.meta.name).lane
    return _resolve_lane(state, lane, message_id)


def _resolve_lane(
    state: InboxLaneState,
    lane: LanePolicy,
    message_id: MessageId,
) -> StepMode:
    match lane:
        case FixedLane():
            return lane.mode
        case ProducingStepLane():
            step_id = _declared_step_id(state, lane, message_id)
            return state.step(step_id).mode
        case _:
            assert_never(lane)


def _declared_step_id(
    state: InboxLaneState,
    lane: ProducingStepLane,
    message_id: MessageId,
) -> StepId:
    # A frame's payload is a JSON object by the frame's own validation, so
    # the one field the lane declares is read without walking the rest of it.
    payload = state.inbox.frame(message_id).payload
    value = payload.get(lane.step_field) if isinstance(payload, dict) else None
    if not isinstance(value, str):
        raise ValueError(
            "task_inbox_lane: a declared producing-Step field holds no Step "
            f"identity; field={lane.step_field!r} message_id={message_id!r} "
            f"actual_type={type(value).__qualname__!r}"
        )
    return StepId(value)


def wait_candidate_deliveries(
    inbox: RunInboxState,
    *,
    after_position: LogPosition,
) -> tuple[RunInboxDelivery, ...]:
    """A Context-owned wait retains progress across execution boundaries.

    One fact may be delivered to several executions. It remains one match,
    so deduplicate by Message identity before the conjunctive assignment.
    """
    candidates: dict[MessageId, RunInboxDelivery] = {}
    for delivery in inbox.deliveries_after(None, after_position):
        first = inbox.first_delivery(delivery.message_id)
        if first is not None and first.position > after_position:
            candidates.setdefault(delivery.message_id, first)
    return tuple(
        sorted(
            candidates.values(),
            key=lambda delivery: (delivery.position, str(delivery.message_id)),
        )
    )


__all__ = [
    "InboxLaneState",
    "PendingLaneClassifier",
    "classify_inbox_lane",
    "next_step_wake_message_ids",
    "pending_inbox_ids",
    "pending_inbox_ids_for_mode",
    "pending_lane_from",
    "settle_special_step_output",
    "step_mode_for_run",
    "wait_candidate_deliveries",
]
