"""A timed suspend parks its Task until its deadline or an earlier wake.

Each case commits a Step exit that suspends with a timeout through the real
`run.record_step_exit` decision, projects it, fires the deadline through `run.fire_suspend_deadline`, and reads the
wake inputs the dispatcher reads to start the Task's next Step.
"""

from __future__ import annotations

import ast

from helpers.builtin_plugins import builtin_registry
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    RUN_ID,
    STEP_ID,
    exit_command,
    project_context_batch,
    recorded_step_batch,
    state_with_active_step,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.notice.message import Message
from perdura.kernel.context.scheduling.models import SchedulePhase, SchedulePurpose
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.run.commands import RunWait
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.kernel.run.suspend_deadline import (
    SUSPEND_DEADLINE_REACHED,
    FireSuspendDeadline,
    decide_fire_suspend_deadline,
)
from perdura.primitive.identities import MessageId

_TIMEOUT = 1.0


def _registry() -> EffectiveMessageDefinitionRegistry:
    return context_message_registry()


def _parked() -> ContextState:
    state = state_with_active_step()
    command = exit_command(
        transition=RunWait(
            message_ids=(),
            reason=RunWaitReason(
                kind=RunWaitReasonKind.REQUESTED, timeout_seconds=_TIMEOUT
            ),
        )
    )
    return project_context_batch(
        state, recorded_step_batch(command, state), definitions=_registry()
    )


def _deadline(state: ContextState):
    (schedule,) = (
        item
        for item in state.schedules.schedules
        if item.purpose is SchedulePurpose.SUSPEND_DEADLINE
    )
    return schedule


def _fire(state: ContextState) -> tuple[ContextState, Message]:
    schedule = _deadline(state)
    batch = decide_fire_suspend_deadline(
        FireSuspendDeadline(
            schedule_id=schedule.schedule_id,
            fired_at=schedule.due_at,
            schedule_message_id=MessageId("deadline-fired"),
            reached_message_id=MessageId("deadline-reached"),
        ),
        state,
    )
    return project_context_batch(state, batch, definitions=_registry()), batch


def _wakes(state: ContextState) -> tuple[MessageId, ...]:
    return next_step_wake_message_ids(
        state, state.run(RUN_ID), pending_lane_from(_registry()), _registry()
    )


def test_a_timed_suspend_with_no_wake_is_woken_by_its_deadline() -> None:
    parked = _parked()
    schedule = _deadline(parked)

    assert parked.run(RUN_ID).phase is RunPhase.WAITING
    assert schedule.phase is SchedulePhase.PENDING
    assert float(schedule.due_at) - float(parked.step(STEP_ID).terminal_at) == (
        _TIMEOUT
    )
    assert _wakes(parked) == ()

    fired, _batch = _fire(parked)

    assert _deadline(fired).phase is SchedulePhase.FIRED
    assert _wakes(fired) == (MessageId("deadline-reached"),)


def test_a_task_another_wake_resumed_is_not_woken_again_by_its_deadline() -> None:
    parked = _parked()
    resumed = parked.model_copy(
        update={
            "runs": tuple(
                run.model_copy(update={"phase": RunPhase.RUNNING})
                if run.invocation.run_id == RUN_ID
                else run
                for run in parked.runs
            )
        }
    )

    fired, batch = _fire(resumed)

    assert SUSPEND_DEADLINE_REACHED in {message.meta.name for message in batch}
    assert _deadline(fired).phase is SchedulePhase.FIRED
    assert _wakes(fired) == ()


def _suspend_parameters() -> frozenset[str]:
    snapshot = builtin_registry().build_tool_docs_snapshot()
    spec = next(item for item in snapshot.tool_specs if item.name == "suspend")
    signature = spec.signature.removeprefix("await ")
    (statement,) = ast.parse(f"def {signature}: ...").body
    if not isinstance(statement, ast.FunctionDef):
        raise TypeError(spec.signature)
    arguments = statement.args
    return frozenset(item.arg for item in (*arguments.args, *arguments.kwonlyargs))


def test_suspend_teaches_its_timeout() -> None:
    assert "timeout" in _suspend_parameters()


def test_a_plain_suspend_registers_no_deadline() -> None:
    state = state_with_active_step()
    batch = recorded_step_batch(exit_command(), state)
    parked = project_context_batch(state, batch, definitions=context_message_registry())

    assert parked.run(RUN_ID).phase is RunPhase.WAITING
    assert not any(
        item.purpose is SchedulePurpose.SUSPEND_DEADLINE
        for item in parked.schedules.schedules
    )
    assert StepMode.NORMAL is parked.step(STEP_ID).mode
