"""Context Work may park only with a wake owed to the exact Run."""

import pytest
from helpers.context_definitions import context_commands, context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    OTHER_RUN_ID,
    RUN_ID,
    delivery,
    exit_command,
    handle_operation,
    inbox,
    state_with_prior_run,
    subscription,
    wait_registration,
    work_item,
)
from helpers.python_values import python_value_ref
from hypothesis import given, settings
from hypothesis import strategies as st
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import (
    OperationPhase,
)
from perdura.abi.plugin.events import CodeActionSpec, MsgActionSpec
from perdura.kernel.config import StepExecutionConfig
from perdura.kernel.context.change import (
    CONTEXT_CHANGED,
    CONTEXT_CHANGED_SCHEMA_VERSION,
    ContextChanged,
    WorkChangeLine,
    WorkChangeTransition,
)
from perdura.kernel.context.events.models import EventState
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.models import WorkItemRecord, WorkPhase, WorkState
from perdura.kernel.context.work.wait import WorkWaitWakeReason
from perdura.kernel.execution.models import StepTerminalKind
from perdura.kernel.execution.step_report import StepReport, StepReportOutcome
from perdura.kernel.execution.step_report_transform import step_report_projection
from perdura.kernel.operation.records import (
    NativeOperationState as OperationState,
)
from perdura.kernel.run.boundary_admission import admit_run_boundary
from perdura.kernel.run.boundary_refusal import RunBoundaryKind, RunBoundaryNextAction
from perdura.kernel.run.commands import RecordStepExit, RunWait
from perdura.kernel.run.definitions import RECORD_STEP_EXIT
from perdura.kernel.run.inbox_lane import InboxLaneState
from perdura.kernel.run.inbox_models import RunInboxState
from perdura.kernel.run.messages import StepExitRecorded
from perdura.kernel.run.parked_waker import holds_a_declared_waker
from perdura.kernel.run.unread_wait_outcome import (
    work_items_with_an_unread_wait_outcome,
)
from perdura.primitive.identities import MessageId, RunId, StepId, StepSeq, WorkItemId

# This file varies Work/inbox/event/operation facts, not the admitted Run.
_PRIOR_RUN_STATE = state_with_prior_run()
_RECORD_STEP_EXIT_DEFINITION = next(
    item
    for item in context_commands(
        StepExecutionConfig(runtime_operation_timeout_seconds=5)
    )
    if item.name == RECORD_STEP_EXIT
)

_EMPTY_RUNINBOXSTATE = RunInboxState()
_EMPTY_WORKSTATE = WorkState()
_EMPTY_EVENTSTATE = EventState()
_EMPTY_OPERATIONSTATE = OperationState()


def _lanes(state: InboxLaneState, run_id: RunId, message_id: MessageId) -> StepMode:
    del state, run_id
    return StepMode.COMPRESSION if str(message_id) == "compression" else StepMode.NORMAL


def _state(
    *items: WorkItemRecord,
    deliveries: RunInboxState = _EMPTY_RUNINBOXSTATE,
    events: EventState = _EMPTY_EVENTSTATE,
    operations: OperationState = _EMPTY_OPERATIONSTATE,
) -> ContextState:
    state = _PRIOR_RUN_STATE
    return ContextState.model_validate(
        {
            **state.model_dump(mode="python"),
            "work": WorkState(items=items),
            "inbox": deliveries,
            "events": events,
            "operations": operations,
        }
    )


def _in_progress(name: str = "in-progress") -> WorkItemRecord:
    return work_item(name=name)


def _wait_outcome(*work_item_ids: WorkItemId, run_id: RunId = RUN_ID) -> RunInboxState:
    outcome = ContextChanged(
        lines=tuple(
            WorkChangeLine(
                transition=WorkChangeTransition.WAIT_RESOLVED,
                goal="settled wait",
                owner_context_id=CONTEXT_ID,
                wake_reason=WorkWaitWakeReason.HANDLE_READY,
                work_item_id=work_item_id,
                registration_id=MessageId("wait-registration"),
            )
            for work_item_id in work_item_ids
        )
    )
    frame, row = delivery(
        f"outcome-{run_id}",
        wake_eligible=True,
        position=1 if run_id == RUN_ID else 2,
        name=CONTEXT_CHANGED,
        run_id=run_id,
    )
    return inbox(
        (
            frame.model_copy(
                update={
                    "schema_version": CONTEXT_CHANGED_SCHEMA_VERSION,
                    "payload": outcome.model_dump(mode="json"),
                }
            ),
            row,
        )
    )


def _admit(state: ContextState) -> RecordStepExit:
    return admit_run_boundary(
        exit_command(),
        state,
        will_be_woken=holds_a_declared_waker(
            state,
            RUN_ID,
            pending_lane=_lanes,
            definitions=context_message_registry(),
            operation_results_wake=True,
        ),
    )


def _is_admitted(command: RecordStepExit) -> bool:
    return (
        isinstance(command.transition, RunWait)
        and command.terminal.kind is StepTerminalKind.COMPLETED
    )


_CODE_ACTION = CodeActionSpec(
    name="dispatch",
    program="print(1)",
    arguments_ref=python_value_ref("event-arguments"),
)


@pytest.mark.parametrize(
    "state",
    [
        _state(
            _in_progress(), operations=OperationState(operations=(handle_operation(),))
        ),
        _state(_in_progress(), events=subscription(action=MsgActionSpec(text="ping"))),
        _state(
            _in_progress(),
            operations=OperationState(
                operations=(handle_operation(run_id=OTHER_RUN_ID),)
            ),
        ),
        _state(
            _in_progress(),
            work_item(name="prior-wait", wait=wait_registration(OTHER_RUN_ID)),
        ),
        _state(
            _in_progress(),
            deliveries=inbox(delivery("inbound", wake_eligible=True, position=1)),
        ),
        _state(_in_progress(), work_item(name="waiter", wait=wait_registration())),
        _state(_in_progress(), deliveries=_wait_outcome(WorkItemId("in-progress"))),
    ],
)
def test_work_in_progress_parks_when_something_will_wake_the_run(
    state: ContextState,
) -> None:
    assert _is_admitted(_admit(state))
    batch = _RECORD_STEP_EXIT_DEFINITION.decision(exit_command(), state)
    (recorded,) = (
        fact.data for fact in batch if isinstance(fact.data, StepExitRecorded)
    )
    assert isinstance(recorded.transition, RunWait)


@pytest.mark.parametrize(
    "state",
    [
        _state(_in_progress()),
        _state(
            _in_progress(),
            operations=OperationState(
                operations=(handle_operation(phase=OperationPhase.SETTLED),)
            ),
        ),
        _state(
            _in_progress(),
            operations=OperationState(
                operations=(handle_operation(through_handle=False),)
            ),
        ),
        _state(_in_progress(), events=subscription(cancelled=True)),
        _state(_in_progress(), events=subscription(fire_count=1)),
        _state(_in_progress(), events=subscription(action=_CODE_ACTION)),
        _state(
            _in_progress(),
            deliveries=inbox(delivery("result", wake_eligible=False, position=1)),
        ),
    ],
)
def test_work_in_progress_does_not_park_when_nothing_will_wake_the_run(
    state: ContextState,
) -> None:
    command = _admit(state)
    assert not _is_admitted(command)
    refusal = command.terminal.error.boundary_refusal
    assert refusal.boundary is RunBoundaryKind.WAIT
    assert WorkItemId("in-progress") in {held.work_item_id for held in refusal.held_by}
    assert all(
        held.phase is WorkPhase.ACTIVE
        and held.next_action is RunBoundaryNextAction.ACTIVE_WITH_NO_WAKER
        for held in refusal.held_by
    )


@pytest.mark.parametrize(
    "items",
    [
        (),
        (work_item(phase=WorkPhase.READY),),
        (work_item(phase=WorkPhase.COMPLETED),),
        (work_item(phase=WorkPhase.CANCELLED),),
    ],
)
def test_a_run_with_no_work_in_progress_parks_with_nothing_to_wake_it(
    items: tuple[WorkItemRecord, ...],
) -> None:
    assert _is_admitted(_admit(_state(*items)))


def test_every_item_in_progress_is_named_when_a_park_is_refused() -> None:
    command = _admit(
        _state(
            _in_progress("first"),
            _in_progress("second"),
            work_item(phase=WorkPhase.READY),
        )
    )
    refusal = command.terminal.error.boundary_refusal
    assert {held.work_item_id for held in refusal.held_by} == {
        WorkItemId("first"),
        WorkItemId("second"),
    }
    assert refusal.compliant_open_items == 1


_PHASES = st.sampled_from(list(WorkPhase))
_ITEM_SHAPES = st.lists(
    st.tuples(_PHASES, st.booleans(), st.booleans(), st.booleans()), max_size=4
)


def _generated_state(
    shapes: list[tuple[WorkPhase, bool, bool, bool]], *, compression_requested: bool
) -> ContextState:
    items = tuple(
        work_item(
            name=f"item-{index}",
            phase=phase,
            wait=wait_registration(RUN_ID if own else OTHER_RUN_ID)
            if holds_wait and phase is WorkPhase.ACTIVE
            else None,
        )
        for index, (phase, holds_wait, _outcome_unread, own) in enumerate(shapes)
    )
    unread = tuple(
        WorkItemId(f"item-{index}")
        for index, (_phase, _wait, outcome, own) in enumerate(shapes)
        if outcome and own
    )
    outcome = _wait_outcome(*unread) if unread else RunInboxState()
    prior_unread = tuple(
        WorkItemId(f"item-{index}")
        for index, (_phase, _wait, unread, own) in enumerate(shapes)
        if unread and not own
    )
    prior_outcome = (
        _wait_outcome(*prior_unread, run_id=OTHER_RUN_ID)
        if prior_unread
        else RunInboxState()
    )
    request = (
        inbox(delivery("compression", wake_eligible=False, position=3))
        if compression_requested
        else RunInboxState()
    )
    return _state(
        *items,
        deliveries=RunInboxState(
            frames=(*outcome.frames, *prior_outcome.frames, *request.frames),
            deliveries=(
                *outcome.deliveries,
                *prior_outcome.deliveries,
                *request.deliveries,
            ),
        ),
    )


@settings(max_examples=300, deadline=None)
@given(shapes=_ITEM_SHAPES, compression_requested=st.booleans())
def test_a_park_the_work_state_alone_admitted_is_still_admitted(
    shapes: list[tuple[WorkPhase, bool, bool, bool]], compression_requested: bool
) -> None:
    state = _generated_state(shapes, compression_requested=compression_requested)
    open_items = state.work.open_items(CONTEXT_ID)
    unread = work_items_with_an_unread_wait_outcome(state, state.run(RUN_ID))
    expected = not any(item.phase is WorkPhase.ACTIVE for item in open_items) or any(
        item.active_wait is not None or item.work_item_id in unread
        for item in open_items
    )
    assert _is_admitted(_admit(state)) or not expected


def test_a_refused_park_names_each_held_goal_once_to_its_agent() -> None:
    goals = ("Compute 6 * 7", "Draft the reply")
    command = _admit(
        _state(
            *(
                _in_progress(f"item-{index}").model_copy(update={"goal": goal})
                for index, goal in enumerate(goals)
            )
        )
    )
    error = command.terminal.error
    assert error is not None
    sentence = step_report_projection(
        StepReport(
            context_id=CONTEXT_ID,
            run_id=RUN_ID,
            step_id=StepId("refused-park"),
            index=StepSeq(0),
            mode=StepMode.NORMAL,
            outcome=StepReportOutcome.FAILED,
            error=error,
        )
    ).error_sentence
    assert sentence == error.agent_sentence
    assert sentence != error.developer.summary
    for held in error.boundary_refusal.held_by:
        assert sentence.count(held.goal) == 1
    for goal in goals:
        assert sentence.count(goal) == 1
    assert "\"'" not in sentence and "'\"" not in sentence
