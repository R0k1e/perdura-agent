"""A Step exit a released build recorded still says that its Run went idle."""

from __future__ import annotations

import pytest
from perdura.abi.execution.run_idle_reason import RunIdleReason
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.run.commands import RunContinue
from perdura.kernel.run.idle import run_idle_view
from perdura.kernel.run.messages import (
    RUN_IDLE,
    STEP_EXIT_RECORDED,
    RunIdle,
    StepExitRecorded,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    RunId,
    RuntimeComponentId,
    StepId,
)


def _recorded(idle: RunIdleReason | None) -> Message:
    return Message(
        meta=MessageMeta(
            id=MessageId("step-exit"),
            name=STEP_EXIT_RECORDED,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("test:idle"),
            ),
            at=OccurredAt(3.0),
        ),
        data=StepExitRecorded(
            context_id=ContextId("context"),
            run_id=RunId("run"),
            step_id=StepId("step"),
            attempt=AttemptOrdinal(1),
            terminal=StepTerminal(
                kind=StepTerminalKind.COMPLETED,
                output=StepOutput(value=None),
                error=None,
            ),
            execution=None,
            transition=RunContinue(),
            phase=RunPhase.RUNNING,
            idle=idle,
        ),
    )


@pytest.mark.parametrize("reason", [RunIdleReason.WAITING, RunIdleReason.COMPLETED])
def test_an_exit_that_ended_the_work_is_read_as_idle(reason: RunIdleReason) -> None:
    view = run_idle_view(_recorded(reason))

    assert view is not None
    assert view.meta.name == RUN_IDLE
    assert view.meta.caused_by == MessageId("step-exit")
    assert view.data == RunIdle(
        context_id=ContextId("context"),
        run_id=RunId("run"),
        step_id=StepId("step"),
        reason=reason,
    )


def test_an_exit_between_two_steps_is_not_idle() -> None:
    assert run_idle_view(_recorded(None)) is None
