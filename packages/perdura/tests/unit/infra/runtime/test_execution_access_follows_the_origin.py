"""Execution access follows the source that made a call, for a Step and for code.

The real access owner decides. Preparation may precede the effect barrier; a
provider command may not.
"""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from helpers.live_code_run import code_call, with_operation
from helpers.native_run_operation_boundary import NativeRunOperationBoundary
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.context_operations import ContextCaller
from perdura.abi.execution.syscall import OperationOutcome, OperationPhase
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.infra.runtime.context_execution_access import LocalContextExecutionAccess
from perdura.kernel.context.code_run_state import CodeGoalRevision
from perdura.kernel.context.operation_source import CodeRunCaller
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.deadline import LocalDeadline
from perdura.primitive.identities import OccurredAt, OperationId

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("permission.admission")]

_CALL = OperationId("call")
_ORIGINS = ("step", "code")

type _Caller = ContextCaller | CodeRunCaller


class _OpenContexts:
    async def require_context_access_held(self, context_id: object) -> None:
        return None


def _boundary(
    tmp_path: Path, origin: str, phase: OperationPhase
) -> tuple[NativeRunOperationBoundary, _Caller]:
    boundary = NativeRunOperationBoundary(tmp_path)
    name = "communication.channel.send"
    if origin == "code":
        code_call(boundary, name, operation_id=_CALL, phase=phase)
        return boundary, CodeRunCaller(
            context_id=boundary.state.record.context_id,
            operation_id=_CALL,
        )
    executor = boundary.executor(name, {}, operation_id=_CALL)
    boundary.state = with_operation(
        boundary.state,
        boundary.state.operations.require(_CALL).model_copy(update={"phase": phase}),
    )
    return boundary, executor.caller


def _access(boundary: NativeRunOperationBoundary, root: Path):
    return LocalContextExecutionAccess(
        contexts=boundary,
        commands=MagicMock(),
        configurations=_OpenContexts(),
        coordinator=boundary.coordinator,
        deadline=LocalDeadline.idle_only,
        instance_root=root,
    )


@pytest.mark.parametrize("origin", _ORIGINS)
async def test_a_provider_command_waits_for_the_effect_barrier(
    tmp_path: Path, origin: str
) -> None:
    boundary, caller = _boundary(tmp_path, origin, OperationPhase.REQUEST_COMMITTED)
    access = _access(boundary, tmp_path)
    async with boundary.coordinator.hold():
        assert await access.preparation_state(caller) == boundary.state
        with pytest.raises(ContextAccessDenied):
            await access.snapshot(caller)


@pytest.mark.parametrize("origin", _ORIGINS)
async def test_a_call_that_executes_reaches_its_provider(
    tmp_path: Path, origin: str
) -> None:
    boundary, caller = _boundary(tmp_path, origin, OperationPhase.EXECUTING)
    async with boundary.coordinator.hold():
        assert await _access(boundary, tmp_path).snapshot(caller) == boundary.state


def _settled(state: ContextState) -> ContextState:
    return with_operation(
        state,
        state.operations.require(_CALL).model_copy(
            update={
                "phase": OperationPhase.SETTLED,
                "outcome": OperationOutcome.FAILED,
                "terminal_at": OccurredAt(11),
            }
        ),
    )


def _code(**change: object) -> Callable[[ContextState], ContextState]:
    return lambda state: state.model_copy(
        update={"code_runs": state.code_runs.model_copy(update=change)}
    )


@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(_settled, id="settled"),
        pytest.param(_code(running=()), id="code-ended"),
        pytest.param(
            _code(goal_revision=CodeGoalRevision(value=1)), id="instructions-changed"
        ),
        pytest.param(
            lambda state: state.model_copy(
                update={
                    "record": state.record.model_copy(
                        update={"lifecycle": ContextLifecycle.CLOSED}
                    )
                }
            ),
            id="closed",
        ),
    ],
)
async def test_code_without_a_live_source_reaches_nothing(
    tmp_path: Path, broken: Callable[[ContextState], ContextState]
) -> None:
    boundary, caller = _boundary(tmp_path, "code", OperationPhase.EXECUTING)
    boundary.state = broken(boundary.state)
    access = _access(boundary, tmp_path)
    async with boundary.coordinator.hold():
        with pytest.raises(ContextAccessDenied):
            await access.snapshot(caller)
        with pytest.raises(ContextAccessDenied):
            await access.preparation_state(caller)


async def test_one_origin_does_not_pass_for_the_other(tmp_path: Path) -> None:
    """Code cannot act through a Step's call, nor a Run through the call of code."""

    of_step, step = _boundary(tmp_path / "step", "step", OperationPhase.EXECUTING)
    of_code, code = _boundary(tmp_path / "code", "code", OperationPhase.EXECUTING)
    assert isinstance(step, ContextCaller)
    attempts: tuple[tuple[NativeRunOperationBoundary, _Caller], ...] = (
        (of_step, CodeRunCaller(context_id=step.context_id, operation_id=_CALL)),
        (of_code, step.model_copy(update={"context_id": code.context_id})),
    )
    for boundary, caller in attempts:
        async with boundary.coordinator.hold():
            with pytest.raises(ContextAccessDenied):
                await _access(boundary, tmp_path).snapshot(caller)
