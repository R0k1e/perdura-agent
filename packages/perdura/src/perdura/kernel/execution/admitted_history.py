"""The one admitted-window rule for Agent-facing exact history.

A Step is inside when its index is at or above the reading Step's recorded
retained-turn window, and the reading Step is inside. A channel or thread
message is inside when its canonical identity was recorded visible on one of
those Steps. Occurrence time is not a membership test, and this module does
not keep a second cursor.
"""

from __future__ import annotations

from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import StepOperationOrigin
from perdura.kernel.context.state import ContextState
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import ContextId, MessageId


class HistoryOutsideWindow(ValueError):
    """A known historical target is not in the calling Step's available window."""

    def __init__(
        self,
        reading: StepProjection,
        *,
        target_context_id: ContextId,
        requested_step: int | None = None,
    ) -> None:
        self.reading_step = int(reading.seq)
        self.floor = admitted_step_floor(reading, past_is_retrievable=False)
        self.target_context_id = target_context_id
        self.requested_step = requested_step
        super().__init__(self.agent_sentence)

    @property
    def agent_sentence(self) -> str:
        return (
            "This exact history is outside the calling Step's admitted window. "
            "Current state, delivered messages and result reads remain available."
        )


def history_reading_step(
    caller_state: ContextState | None,
    caller: ContextCaller,
    *,
    target_context_id: ContextId,
    past_is_retrievable: bool,
) -> StepProjection | None:
    """Resolve bounded reads from their canonical calling operation, not the target.

    Context-local Step numbers cannot prove cross-Context window membership.
    Such a read remains unavailable without retrievable history; independent
    current-state and result reads do not pass through this boundary.
    """

    if past_is_retrievable:
        return None
    if caller_state is None or caller_state.record.context_id != caller.context_id:
        raise ValueError("Exact history requires its recorded caller Context")
    operation = caller_state.operations.get(caller.operation_id)
    if (
        operation is None
        or operation.context_id != caller.context_id
        or operation.run_id != caller.run_id
        or not isinstance(operation.origin, StepOperationOrigin)
    ):
        raise ValueError("Exact history requires its recorded calling Step")
    reading = caller_state.step(operation.origin.step_id)
    if reading.context_id != caller.context_id or reading.run_id != caller.run_id:
        raise ValueError("Exact history calling Step belongs to another execution")
    if target_context_id != caller.context_id:
        raise HistoryOutsideWindow(reading, target_context_id=target_context_id)
    return reading


def admitted_step_floor(
    reading: StepProjection, *, past_is_retrievable: bool
) -> int | None:
    """The Step index below which exact history is outside the admitted window.

    ``None`` means the read is not bounded: the past is retrievable, or the
    recorded window retains every Step. A missing window when the past is not
    retrievable keeps only the reading Step, so an unrecorded window cannot
    become an unbounded read.
    """

    if past_is_retrievable:
        return None
    window = reading.retained_turn_window
    if window is None:
        return int(reading.seq)
    evicted = window.evicted_before(int(reading.seq))
    if evicted is None:
        return None
    return int(evicted)


def step_is_inside(
    step: StepProjection,
    *,
    reading: StepProjection,
    floor: int | None,
) -> bool:
    """Whether ``step`` is inside the reading Step's admitted window."""

    if step.context_id != reading.context_id or int(step.seq) > int(reading.seq):
        return False
    if step.step_id == reading.step_id:
        return True
    return floor is None or int(step.seq) >= floor


def retained_visible_message_ids(
    state: ContextState,
    reading: StepProjection,
    *,
    past_is_retrievable: bool,
) -> frozenset[MessageId] | None:
    """Message identities recorded visible on Steps the admitted window retains.

    ``None`` means no identity filter, which is the retrievable past. Otherwise
    the set is the inbox identities and the recorded visible-message identities
    of every Step inside the window, and it always includes the reading Step.
    """

    if past_is_retrievable:
        return None
    floor = admitted_step_floor(reading, past_is_retrievable=False)
    identities: set[MessageId] = set()
    saw_reading = False
    for step in state.steps:
        if not step_is_inside(step, reading=reading, floor=floor):
            continue
        if step.step_id == reading.step_id:
            saw_reading = True
        _collect_visible_message_ids(identities, state, step)
    if not saw_reading:
        _collect_visible_message_ids(identities, state, reading)
    return frozenset(identities)


def _collect_visible_message_ids(
    identities: set[MessageId],
    state: ContextState,
    step: StepProjection,
) -> None:
    identities.update(step.inbox_message_ids)
    prompt = state.step_prompts.get(step.step_id)
    if prompt is None:
        return
    identities.update(
        message.meta.message_id for message in prompt.recorded_visible_messages
    )


__all__ = [
    "HistoryOutsideWindow",
    "admitted_step_floor",
    "history_reading_step",
    "retained_visible_message_ids",
    "step_is_inside",
]
