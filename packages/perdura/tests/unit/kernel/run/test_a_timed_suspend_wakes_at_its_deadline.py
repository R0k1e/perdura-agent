"""A timed suspend parks its Task until its deadline or an earlier wake.

Each case commits a Step exit that suspends with a timeout through the real
`run.record_step_exit` decision, projects it under the rung's resolved wake
rule, fires the deadline through `run.fire_suspend_deadline`, and reads the
wake inputs the dispatcher reads to start the Task's next Step.
"""

from __future__ import annotations

import ast

import pytest
from helpers.builtin_plugins import builtin_registry
from helpers.context_definitions import context_message_registry
from helpers.declared_waker_fixtures import (
    CONTEXT_ID,
    RUN_ID,
    SOURCE,
    STEP_ID,
    exit_command,
    project_context_batch,
    recorded_step_batch,
    state_with_active_step,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.run_wait_reason import RunWaitReason, RunWaitReasonKind
from perdura.abi.execution.step_mode import StepMode
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.notice.message import Message, MessageMeta
from perdura.abi.tool.handle_ready import HandleReady, WebDownloadIdentity
from perdura.app.ablation_surfaces import event_wake_mode
from perdura.kernel.ablation import AblationLevel, AblationPolicy
from perdura.kernel.context.event_wake import delivery_wake_rule
from perdura.kernel.context.scheduling.models import SchedulePhase, SchedulePurpose
from perdura.kernel.context.state import ContextState
from perdura.kernel.messaging.definition_installation import (
    EffectiveMessageDefinitionRegistry,
)
from perdura.kernel.operation.handle_ready import HANDLE_READY
from perdura.kernel.run.commands import RunWait
from perdura.kernel.run.inbox_lane import next_step_wake_message_ids, pending_lane_from
from perdura.kernel.run.suspend_deadline import (
    SUSPEND_DEADLINE_REACHED,
    FireSuspendDeadline,
    decide_fire_suspend_deadline,
)
from perdura.primitive.identities import MessageId, OccurredAt, OperationId

_TIMEOUT = 1.0


def _registry(level: AblationLevel) -> EffectiveMessageDefinitionRegistry:
    policy = AblationPolicy(level=level)
    return context_message_registry(delivery_wake_rule(event_wake_mode(policy)))


def _parked(level: AblationLevel) -> ContextState:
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
        state, recorded_step_batch(command, state), definitions=_registry(level)
    )


def _deadline(state: ContextState):
    (schedule,) = (
        item
        for item in state.schedules.schedules
        if item.purpose is SchedulePurpose.SUSPEND_DEADLINE
    )
    return schedule


def _fire(state: ContextState, level: AblationLevel) -> tuple[ContextState, Message]:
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
    return project_context_batch(state, batch, definitions=_registry(level)), batch


def _wakes(state: ContextState, level: AblationLevel) -> tuple[MessageId, ...]:
    return next_step_wake_message_ids(
        state, state.run(RUN_ID), pending_lane_from(_registry(level)), _registry(level)
    )


@pytest.mark.parametrize(
    "level", [AblationLevel.MINUS_N, AblationLevel.MINUS_W, AblationLevel.FULL], ids=str
)
def test_a_timed_suspend_with_no_wake_is_woken_by_its_deadline(
    level: AblationLevel,
) -> None:
    parked = _parked(level)
    schedule = _deadline(parked)

    assert parked.run(RUN_ID).phase is RunPhase.WAITING
    assert schedule.phase is SchedulePhase.PENDING
    assert float(schedule.due_at) - float(parked.step(STEP_ID).terminal_at) == (
        _TIMEOUT
    )
    assert _wakes(parked, level) == ()

    fired, _batch = _fire(parked, level)

    assert _deadline(fired).phase is SchedulePhase.FIRED
    assert _wakes(fired, level) == (MessageId("deadline-reached"),)


@pytest.mark.parametrize("level", [AblationLevel.MINUS_W], ids=str)
def test_a_ready_handle_alone_does_not_end_a_timed_suspend_without_the_work_lifecycle(
    level: AblationLevel,
) -> None:
    ready = Message(
        meta=MessageMeta(
            id=MessageId("ready"), name=HANDLE_READY, source=SOURCE, at=OccurredAt(6.5)
        ),
        data=HandleReady(
            context_id=CONTEXT_ID,
            operation_id=OperationId("background-operation"),
            owner_run_id=RUN_ID,
            identity=WebDownloadIdentity(
                download_id="background-operation", url="https://example.invalid/a"
            ),
            operation="web.download",
            status=OperationOutcome.SUCCEEDED,
        ),
    )
    parked = project_context_batch(
        _parked(level), (ready,), definitions=_registry(level)
    )

    assert _wakes(parked, level) == ()
    fired, _batch = _fire(parked, level)
    assert _wakes(fired, level) == (MessageId("deadline-reached"),)


def test_a_task_another_wake_resumed_is_not_woken_again_by_its_deadline() -> None:
    parked = _parked(AblationLevel.MINUS_W)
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

    fired, batch = _fire(resumed, AblationLevel.MINUS_W)

    assert SUSPEND_DEADLINE_REACHED in {message.meta.name for message in batch}
    assert _deadline(fired).phase is SchedulePhase.FIRED
    assert _wakes(fired, AblationLevel.MINUS_W) == ()


def _suspend_parameters(level: AblationLevel) -> frozenset[str]:
    snapshot = builtin_registry(AblationPolicy(level=level)).build_tool_docs_snapshot()
    spec = next(item for item in snapshot.tool_specs if item.name == "suspend")
    signature = spec.signature.removeprefix("await ")
    (statement,) = ast.parse(f"def {signature}: ...").body
    if not isinstance(statement, ast.FunctionDef):
        raise TypeError(spec.signature)
    arguments = statement.args
    return frozenset(item.arg for item in (*arguments.args, *arguments.kwonlyargs))


@pytest.mark.parametrize("level", list(AblationLevel), ids=str)
def test_every_rung_teaches_the_suspend_timeout(level: AblationLevel) -> None:
    assert "timeout" in _suspend_parameters(level)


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
