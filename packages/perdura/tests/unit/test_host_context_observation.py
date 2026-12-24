"""Native observation preserves bounded waits and committed execution evidence."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import anyio
import pytest
from helpers import host_context_observation as observation
from helpers.held_loop_clock import settle_without_elapsed_time
from helpers.host_context_observation import wait_for_run_phase
from helpers.long_context_history import long_context
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import (
    OperationPhase,
    StepOperationOrigin,
    SyscallName,
    SyscallRequest,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.kernel.context.state import ContextState
from perdura.kernel.operation.records import NativeOperationRecord
from perdura.kernel.run.models import SETTLED_RUN_PHASES
from perdura.primitive.identities import ContextId, MessageId, OccurredAt, OperationId


def _snapshot(*, executing: bool, runs: int = 1) -> ContextState:
    state = long_context(runs=runs, steps_per_run=1, messages_per_run=0).state
    run = state.runs[-1]
    configured = run.model_copy(
        update={
            "configuration": run.configuration.model_copy(
                update={
                    "settings": run.configuration.settings.model_copy(
                        update={"code_program_timeout_seconds": 30.0}
                    )
                }
            )
        }
    )
    state = state.with_execution(configured)
    if executing:
        step = state.steps_of(configured.invocation.run_id)[-1]
        operation = NativeOperationRecord(
            host_handle_source_operation_id=None,
            operation_id=OperationId("sandbox:first-operation"),
            context_id=state.record.context_id,
            run_id=configured.invocation.run_id,
            origin=StepOperationOrigin(step_id=step.step_id),
            request=SyscallRequest(
                name=SyscallName("file.show"),
                result_authority=MessageAuthority.RUNTIME,
                arguments={"path": "report.md"},
            ),
            request_message_id=MessageId("sandbox:first-operation:requested"),
            requested_at=OccurredAt(102.0),
            deadline_at=None,
            phase=OperationPhase.EXECUTING,
        )
        state = state.model_copy(
            update={"operations": state.operations.append(operation)}
        )
    return ContextState.model_validate(state.model_dump(mode="python"))


class _SilentSubscription:
    def __init__(self) -> None:
        self.closed = False
        self.receiving = False
        self.on_receive: Callable[[], None] = lambda: None

    async def receive(self) -> None:
        self.receiving = True
        self.on_receive()
        await anyio.sleep_forever()

    async def aclose(self) -> None:
        self.closed = True


class _FrozenContextRuntime:
    def __init__(self, state: ContextState) -> None:
        self.state = state
        self.subscription = _SilentSubscription()

    async def current(self, context_id: ContextId) -> ContextState:
        return self.resident_state(context_id)

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != self.state.record.context_id:
            raise ValueError("Unknown Context")
        return self.state

    def subscribe(self, context_id: ContextId) -> _SilentSubscription:
        self.resident_state(context_id)
        return self.subscription


class _UnopenedContextRuntime(_FrozenContextRuntime):
    async def current(self, context_id: ContextId) -> ContextState:
        await anyio.sleep_forever()
        return self.resident_state(context_id)


def _settled(phase: RunPhase) -> ContextState:
    original = _snapshot(executing=False)
    run = original.runs[-1].model_copy(update={"phase": phase, "step_ids": ()})
    return ContextState(
        record=original.record,
        communication=original.communication,
        runs=(run,),
    )


def test_an_executing_step_past_twice_its_admitted_timeout_is_a_hang() -> None:
    state = _snapshot(executing=True)
    cause = observation.executing_step_wait_exceeded(
        state, now=163.0, run_id=state.runs[-1].invocation.run_id
    )
    assert cause is not None
    assert "30.0s" in cause
    assert str(state.runs[-1].invocation.run_id) in cause


def test_an_executing_step_inside_twice_the_timeout_is_not_a_hang() -> None:
    state = _snapshot(executing=True)
    assert observation.executing_step_wait_exceeded(state, now=162.0) is None


def test_a_step_without_sandbox_evidence_uses_the_cold_start_budget() -> None:
    state = _snapshot(executing=False)
    assert observation.executing_step_wait_exceeded(state, now=800.0) is None


def test_context_wait_sees_other_runs_but_run_wait_is_exact() -> None:
    state = _snapshot(executing=True, runs=2)
    cause = observation.executing_step_wait_exceeded(state, now=163.0)
    assert cause is not None
    assert str(state.runs[-1].invocation.run_id) in cause
    assert (
        observation.executing_step_wait_exceeded(
            state, now=163.0, run_id=state.runs[0].invocation.run_id
        )
        is None
    )


def test_observation_backstop_is_three_hundred_seconds() -> None:
    assert RUNTIME_OBSERVATION_BUDGET_SECONDS == 300.0


@pytest.mark.anyio
async def test_an_evidenced_compute_overrun_fails_without_another_notification() -> (
    None
):
    snapshot = _snapshot(executing=True)
    runtime = _FrozenContextRuntime(snapshot)
    host = SimpleNamespace(services=SimpleNamespace(runtime=runtime))
    # On a held loop clock no notification and no backstop can arrive: the
    # recorded evidence alone has to end the wait.
    with pytest.raises(AssertionError, match="exceeds"):
        await settle_without_elapsed_time(
            wait_for_run_phase(
                host,
                context_id=str(snapshot.record.context_id),
                run_id=str(snapshot.runs[-1].invocation.run_id),
                phase=RunPhase.WAITING,
            )
        )
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_the_compute_deadline_is_checked_even_without_a_new_notification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _snapshot(executing=True)
    runtime = _FrozenContextRuntime(snapshot)
    host = SimpleNamespace(services=SimpleNamespace(runtime=runtime))
    now = 161.0

    def advance_past_deadline() -> None:
        nonlocal now
        now = 163.0

    runtime.subscription.on_receive = advance_past_deadline
    monkeypatch.setattr(observation, "time", lambda: now)
    with pytest.raises(AssertionError, match="exceeds"):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await wait_for_run_phase(
                host,
                context_id=str(snapshot.record.context_id),
                run_id=str(snapshot.runs[-1].invocation.run_id),
                phase=RunPhase.WAITING,
            )
    assert runtime.subscription.closed


@pytest.mark.anyio
@pytest.mark.parametrize(
    "terminal", sorted(SETTLED_RUN_PHASES - {RunPhase.WAITING}, key=str)
)
async def test_wait_for_waiting_fails_immediately_when_the_run_has_ended(
    terminal: RunPhase,
) -> None:
    snapshot = _settled(terminal)
    runtime = _FrozenContextRuntime(snapshot)
    host = SimpleNamespace(services=SimpleNamespace(runtime=runtime))
    with pytest.raises(
        AssertionError, match="Inference settled before reaching waiting"
    ):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await wait_for_run_phase(
                host,
                context_id=str(snapshot.record.context_id),
                run_id=str(snapshot.runs[-1].invocation.run_id),
                phase=RunPhase.WAITING,
            )
    assert not runtime.subscription.receiving
    assert runtime.subscription.closed


@pytest.mark.anyio
@pytest.mark.parametrize("phase", (RunPhase.WAITING, RunPhase.SUCCEEDED))
async def test_wait_returns_when_the_requested_phase_is_already_recorded(
    phase: RunPhase,
) -> None:
    snapshot = _settled(phase)
    runtime = _FrozenContextRuntime(snapshot)
    host = SimpleNamespace(services=SimpleNamespace(runtime=runtime))
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        await wait_for_run_phase(
            host,
            context_id=str(snapshot.record.context_id),
            run_id=str(snapshot.runs[-1].invocation.run_id),
            phase=phase,
        )
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_a_context_that_never_opens_fails_the_wait_at_its_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    snapshot = _settled(RunPhase.SUCCEEDED)
    runtime = _UnopenedContextRuntime(snapshot)
    host = SimpleNamespace(services=SimpleNamespace(runtime=runtime))
    monkeypatch.setattr(observation, "RUNTIME_OBSERVATION_BUDGET_SECONDS", 0.0)
    with pytest.raises(AssertionError, match="did not open"):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await wait_for_run_phase(
                host,
                context_id=str(snapshot.record.context_id),
                run_id=str(snapshot.runs[-1].invocation.run_id),
                phase=RunPhase.SUCCEEDED,
            )
