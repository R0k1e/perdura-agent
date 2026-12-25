"""A wait on a running Host ends when the Context says so, or says why not."""

from __future__ import annotations

from types import SimpleNamespace

import anyio
import pytest
from helpers import host_context_observation as observation
from helpers.context_view import ContextView
from helpers.held_loop_clock import settle_without_elapsed_time
from helpers.host_context_observation import wait_for_run_phase
from helpers.long_context_history import long_context
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.upgraded_history import upgraded_state
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId


class _SilentSubscription:
    def __init__(self) -> None:
        self.closed = False
        self.receiving = False

    async def receive(self) -> None:
        self.receiving = True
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
    original = long_context(runs=1, steps_per_run=1, messages_per_run=0).state
    run = original.runs[-1].model_copy(update={"phase": phase})
    return upgraded_state(original.model_copy(update={"runs": (run,)}))


def _inference_id(state: ContextState) -> str:
    return str(ContextView(state).inference_facts[-1].inference_id)


def _host(runtime: _FrozenContextRuntime) -> SimpleNamespace:
    return SimpleNamespace(services=SimpleNamespace(runtime=runtime))


def test_observation_backstop_is_three_hundred_seconds() -> None:
    assert RUNTIME_OBSERVATION_BUDGET_SECONDS == 300.0


@pytest.mark.anyio
@pytest.mark.parametrize("terminal", (RunPhase.FAILED, RunPhase.CANCELLED))
async def test_a_wait_fails_at_once_when_the_inference_has_ended_otherwise(
    terminal: RunPhase,
) -> None:
    runtime = _FrozenContextRuntime(_settled(terminal))
    with pytest.raises(
        AssertionError, match="Inference settled before reaching succeeded"
    ):
        # On a held loop clock neither a notification nor the backstop arrives.
        await settle_without_elapsed_time(
            wait_for_run_phase(
                _host(runtime),
                context_id=str(runtime.state.record.context_id),
                run_id=_inference_id(runtime.state),
                phase=RunPhase.SUCCEEDED,
            )
        )
    assert not runtime.subscription.receiving
    assert runtime.subscription.closed


@pytest.mark.anyio
@pytest.mark.parametrize("phase", (RunPhase.FAILED, RunPhase.SUCCEEDED))
async def test_a_wait_returns_when_the_phase_is_already_recorded(
    phase: RunPhase,
) -> None:
    runtime = _FrozenContextRuntime(_settled(phase))
    await settle_without_elapsed_time(
        wait_for_run_phase(
            _host(runtime),
            context_id=str(runtime.state.record.context_id),
            run_id=_inference_id(runtime.state),
            phase=phase,
        )
    )
    assert runtime.subscription.closed


@pytest.mark.anyio
async def test_a_wait_that_runs_out_says_what_it_waited_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(observation, "RUNTIME_OBSERVATION_BUDGET_SECONDS", 0.0)
    runtime = _FrozenContextRuntime(_settled(RunPhase.SUCCEEDED))
    with pytest.raises(AssertionError, match="never reached a second inference"):
        await observation.wait_for_context_state(
            _host(runtime),
            context_id=str(runtime.state.record.context_id),
            predicate=lambda view: len(view.inference_facts) == 2,
            what="a second inference",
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
                run_id=_inference_id(snapshot),
                phase=RunPhase.SUCCEEDED,
            )
