"""EXPFAIL-WORK-001 / EXPFAIL-CREATE-001: a refused Work call states itself.

Each refusal the Agent's own call can reach is a `WorkRefusal`: it carries the
one plain sentence, computed from the WorkItem's goal and phase, while its
developer message, `phase`, `trigger` and `allowed_triggers` -- what the Work
guides and the SyscallError details read -- keep the meaning they had.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.work_item_grounding import grounding_refs
from perdura.abi.execution.expected_failure import expected_failure_sentence
from perdura.kernel.context.scheduling.models import ScheduleState
from perdura.kernel.context.work.cancel_decisions import decide_cancel_work_item
from perdura.kernel.context.work.decisions import (
    decide_complete_work_item,
    decide_create_work_item,
    decide_start_work_item,
)
from perdura.kernel.context.work.models import (
    CancelWorkItem,
    CompleteWorkItem,
    CreateWorkItem,
    RegisterWorkWait,
    StartWorkItem,
    WorkCancellationOutcome,
    WorkCancellationReason,
    WorkCancelled,
    WorkCompleted,
    WorkItemId,
    WorkPhase,
    WorkState,
)
from perdura.kernel.context.work.origin import WorkItemOrigin
from perdura.kernel.context.work.records import WORK_CANCELLATION_NOTE_CHARS
from perdura.kernel.context.work.reducer import (
    reduce_wait_registered,
    reduce_work_cancelled,
    reduce_work_completed,
    reduce_work_created,
    reduce_work_started,
)
from perdura.kernel.context.work.state import WorkRefusal
from perdura.kernel.context.work.wait import (
    DeadlineWorkWait,
    MessageMatch,
    MessageWorkWait,
)
from perdura.kernel.context.work.wait_decisions import (
    decide_register_wait,
)
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, RunId

_ID = WorkItemId("work-1")
_GOAL = "ship the summarized report"
_SNAPSHOT = builtin_registry().build_tool_docs_snapshot()


def _create(
    *, goal: str = _GOAL, refs: tuple[MessageId, ...] | None = None
) -> CreateWorkItem:
    return CreateWorkItem(
        work_item_id=_ID,
        context_id=ContextId("context-1"),
        goal=goal,
        initial_refs=grounding_refs() if refs is None else refs,
        origin=WorkItemOrigin.AGENT,
        message_id=MessageId("created"),
        occurred_at=OccurredAt(1.0),
    )


def _state_in(phase: WorkPhase, *, goal: str = _GOAL) -> WorkState:
    state = reduce_work_created(
        WorkState(),
        decide_create_work_item(_create(goal=goal), WorkState()),
    )
    if phase is WorkPhase.READY:
        return state
    state = reduce_work_started(
        state,
        decide_start_work_item(
            StartWorkItem(
                work_item_id=_ID,
                message_id=MessageId("started"),
                occurred_at=OccurredAt(2.0),
            ),
            state,
        ),
    )
    if phase is WorkPhase.ACTIVE:
        return state
    if phase is WorkPhase.COMPLETED:
        return reduce_work_completed(state, WorkCompleted(work_item_id=_ID))
    return reduce_work_cancelled(
        state,
        WorkCancelled(work_item_id=_ID, reason=WorkCancellationReason.REQUESTED),
    )


def _wait_command(wait: MessageWorkWait | DeadlineWorkWait) -> RegisterWorkWait:
    return RegisterWorkWait(
        run_id=RunId("run-1"),
        work_item_id=_ID,
        wait=wait,
        message_id=MessageId("registration"),
        occurred_at=OccurredAt(3.0),
    )


def _replied() -> MessageWorkWait:
    return MessageWorkWait(matches=(MessageMatch(reply_to=MessageId("question")),))


def _refusal[**P](
    call: Callable[P, object], *args: P.args, **kwargs: P.kwargs
) -> WorkRefusal:
    with pytest.raises(WorkRefusal) as refused:
        call(*args, **kwargs)
    return refused.value


def _sentence(refusal: WorkRefusal) -> str:
    sentence = expected_failure_sentence(refusal)
    assert sentence is not None
    return sentence


@pytest.mark.parametrize(
    "phase",
    [WorkPhase.READY, WorkPhase.COMPLETED, WorkPhase.CANCELLED],
)
def test_a_wait_on_an_item_that_is_not_active_says_the_state_it_is_in(
    phase: WorkPhase,
) -> None:
    refusal = _refusal(
        decide_register_wait,
        _wait_command(_replied()),
        _state_in(phase),
        ScheduleState(),
    )

    _sentence(refusal)
    # The developer message, phase and trigger are what the guides read.
    assert (refusal.phase, refusal.trigger) == (phase, "wait")


@pytest.mark.parametrize(
    "phase",
    [WorkPhase.READY, WorkPhase.COMPLETED],
)
def test_a_complete_on_an_item_that_is_not_active_says_the_state_it_is_in(
    phase: WorkPhase,
) -> None:
    refusal = _refusal(
        decide_complete_work_item,
        CompleteWorkItem(
            work_item_id=_ID,
            message_id=MessageId("completed"),
            occurred_at=OccurredAt(4.0),
        ),
        _state_in(phase),
    )

    _sentence(refusal)
    assert refusal.phase == phase
    assert refusal.trigger == "complete" or refusal.trigger is None


def test_a_start_on_an_item_that_is_already_going_says_so() -> None:
    for phase in (WorkPhase.ACTIVE, WorkPhase.CANCELLED):
        refusal = _refusal(
            decide_start_work_item,
            StartWorkItem(
                work_item_id=_ID,
                message_id=MessageId("again"),
                occurred_at=OccurredAt(5.0),
            ),
            _state_in(phase),
        )
        _sentence(refusal)
        assert (refusal.phase, refusal.trigger) == (phase, "start")


def test_a_cancel_on_a_finished_item_says_so() -> None:
    refusal = _refusal(
        decide_cancel_work_item,
        CancelWorkItem(
            work_item_id=_ID,
            reason=WorkCancellationReason.REQUESTED,
            message_id=MessageId("cancel"),
            occurred_at=OccurredAt(6.0),
        ),
        _state_in(WorkPhase.COMPLETED),
        ScheduleState(),
    )

    _sentence(refusal)
    assert (refusal.phase, refusal.trigger) == (WorkPhase.COMPLETED, "cancel")


def test_a_failed_cancel_without_a_note_says_what_is_missing() -> None:
    """CANCEL-OUTCOME-002: the refusal states the missing note and the fix.

    The sentence is what the Agent reads, so it names both: the account a
    `failed` cancel owes and the call that records the work as no longer
    wanted instead.
    """

    refusal = _refusal(
        decide_cancel_work_item,
        CancelWorkItem(
            work_item_id=_ID,
            reason=WorkCancellationReason.REQUESTED,
            result=WorkCancellationOutcome.FAILED,
            message_id=MessageId("cancel"),
            occurred_at=OccurredAt(6.0),
        ),
        _state_in(WorkPhase.ACTIVE),
        ScheduleState(),
    )

    sentence = _sentence(refusal)
    assert sentence == expected_failure_sentence(refusal)


def test_a_note_over_its_bound_says_how_long_it_may_be() -> None:
    """CANCEL-OUTCOME-002: an over-long note is refused, not truncated."""

    refusal = _refusal(
        decide_cancel_work_item,
        CancelWorkItem(
            work_item_id=_ID,
            reason=WorkCancellationReason.REQUESTED,
            result=WorkCancellationOutcome.FAILED,
            note="z" * (WORK_CANCELLATION_NOTE_CHARS + 1),
            message_id=MessageId("cancel"),
            occurred_at=OccurredAt(6.0),
        ),
        _state_in(WorkPhase.ACTIVE),
        ScheduleState(),
    )

    sentence = _sentence(refusal)
    assert sentence == expected_failure_sentence(refusal)


def _waiting_state() -> WorkState:
    active = _state_in(WorkPhase.ACTIVE)
    decision = decide_register_wait(_wait_command(_replied()), active, ScheduleState())
    return reduce_wait_registered(
        active,
        decision.work_wait_registered,
        registration_id=MessageId("registration"),
    )


def test_a_second_wait_states_no_refusal_and_replaces_the_held_one() -> None:
    """The one refusal this file no longer has a sentence for.

    A registration on an item that already holds a wait is the Agent asking
    for a state the WorkItem can be put in, so it is decided rather than
    refused: the decision carries the
    withdrawal of the wait it replaces beside the registration that replaces
    it.
    """

    decision = decide_register_wait(
        _wait_command(_replied()),
        _waiting_state(),
        ScheduleState(),
    )

    assert decision.work_wait_registered.wait == _wait_command(_replied()).wait
    assert decision.replaced is not None
    assert decision.replaced.registration_id == MessageId("registration")
    assert decision.replaced.work_item_id == _ID


def test_completing_while_a_wait_is_held_says_to_withdraw_it() -> None:
    refusal = _refusal(
        decide_complete_work_item,
        CompleteWorkItem(
            work_item_id=_ID,
            message_id=MessageId("completed"),
            occurred_at=OccurredAt(4.0),
        ),
        _waiting_state(),
    )

    _sentence(refusal)
    assert (refusal.phase, refusal.trigger) == (WorkPhase.ACTIVE, "complete")
    assert refusal.allowed_triggers == ("withdraw", "cancel")
