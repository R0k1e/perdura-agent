"""A counted timer tells its Agent when it has used its last firing.

The real Host and Schedule service use a clock held by the test. The Agent
subscribes to two timers, cancels one and ends its inference. Moving the clock
to the final firing wakes the Agent once per firing of the remaining timer.
The model's actual inputs identify the subscription, ordinal and final firing.
"""

from __future__ import annotations

from pathlib import Path
from time import time

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_input_facts
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
    TimerEventValue,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.models import EventFired, EventSubscriptionRecord
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import OccurredAt
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    IdempotencyKey,
)
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("runtime.events")]

_FIRES = 2
_INTERVAL = 0.5


class _HeldClock:
    """The schedule clock and command time, moved only by the test."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = OccurredAt(time())
        self._changed = anyio.Event()
        clock = self

        async def wait_until(_clock: SystemScheduleClock, _due_at: OccurredAt) -> None:
            await clock._changed.wait()

        monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
        monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _: clock.now)

    def move_to(self, instant: float) -> None:
        self.now = OccurredAt(instant)
        previous, self._changed = self._changed, anyio.Event()
        previous.set()


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed events.subscribe program whose firings wake the Agent; it runs no shell command.",
)
def _subscribe_program():
    return code_tool_turn(
        "Subscribing a counted timer and one I cancel.",
        f"""ticks = await events.subscribe(
    source=events.source.timer.every({_INTERVAL}, max_fires={_FIRES}),
)
other = await events.subscribe(
    source=events.source.timer.every({_INTERVAL}, max_fires={_FIRES}),
)
await other.unsubscribe()""",
    )


def _agent_subscriptions(state: ContextState) -> list[EventSubscriptionRecord]:
    return [
        record
        for record in state.events.subscriptions
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
    ]


def _ready_with_one_cancelled(state: ContextState) -> bool:
    return sorted(record.status for record in _agent_subscriptions(state)) == sorted(
        (EventSubscriptionStatus.ACTIVE, EventSubscriptionStatus.CANCELLED)
    ) and any(note.text == "The timers are ready." for note in state.code_runs.notes)


def _next_firing_time(state: ContextState) -> float:
    (counted,) = (
        record.subscription.subscription_id
        for record in _agent_subscriptions(state)
        if record.status is EventSubscriptionStatus.ACTIVE
    )
    (pending,) = (
        schedule
        for schedule in state.schedules.pending()
        if getattr(schedule.target, "subscription_id", None) == counted
    )
    return float(pending.due_at)


async def test_a_counted_timer_reports_its_end_and_a_cancelled_one_stays_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _subscribe_program(),
            "The timers are ready.",
            "The first timer fired.",
            "The last timer fired.",
        ),
    ) as inference:
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Run a counted timer and collect what it reports",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("counted-timer"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            ready = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_ready_with_one_cancelled,
                what="the Agent to cancel one timer and end its inference",
            )
            (subscribed,) = ready.code_runs.settled
            assert subscribed.outcome is CodeRunOutcome.SUCCEEDED, subscribed.traceback
            (counted,) = (
                str(record.subscription.subscription_id)
                for record in _agent_subscriptions(ready)
                if record.status is EventSubscriptionStatus.ACTIVE
            )
            clock.move_to(_next_firing_time(ready))
            first = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    note.text == "The first timer fired."
                    for note in state.code_runs.notes
                ),
                what="the inference woken by the first firing to end",
            )
            clock.move_to(_next_firing_time(first))
            await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: any(
                    note.text == "The last timer fired."
                    for note in state.code_runs.notes
                ),
                what="the inference woken by the last firing to end",
            )
            assert inference.request_count == 4
            firings = [
                EventFired.model_validate(fact["body"])
                for fact in native_input_facts(inference, kinds={"event.fired"})
            ]

    assert len(firings) == _FIRES
    assert all(str(fact.subscription_id) == counted for fact in firings)
    assert all(isinstance(fact.source, TimerEventValue) for fact in firings)
    assert [
        fact.source.fire_ordinal
        for fact in firings
        if isinstance(fact.source, TimerEventValue)
    ] == list(range(1, _FIRES + 1))
    assert [fact.last_firing for fact in firings] == [False, True]
