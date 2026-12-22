"""A counted subscription remains visible between its native inference wakes."""

from ast import literal_eval
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.native_inference_inputs import native_input_facts
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.events import TimerEventValue
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.events.models import EventFired
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import OccurredAt
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
)
from returns.result import Success

pytestmark = pytest.mark.contract_family("runtime.events")

_TIMER_FIRES = 4
_TIMER_INTERVAL_SECONDS = 4.0


class _HeldClock:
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


def _timer(state: ContextState):
    (event,) = [
        item
        for item in state.events.subscriptions
        if item.subscription.origin.value == "agent"
    ]
    return event


def _next_due(state: ContextState) -> float:
    (pending,) = [
        schedule
        for schedule in state.schedules.pending()
        if getattr(schedule.target, "subscription_id", None)
        == _timer(state).subscription.subscription_id
    ]
    return float(pending.due_at)


def _subscriptions(payload: object) -> tuple[str, ...]:
    """The subscription Handles the request's current state shows."""

    assert isinstance(payload, dict)
    text = str(payload["messages"][-1]["content"])
    _, separator, tail = text.partition("[Current state]\n")
    if not separator:
        return ()
    return tuple(
        line
        for line in tail.split("\n\n[", 1)[0].splitlines()
        if ": EventSubscriptionHandle" in line
    )


@pytest.mark.anyio
async def test_each_fired_timer_wakes_an_idle_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    clock = _HeldClock(monkeypatch)
    store_root = tmp_path / "instance"
    read_timer = code_tool_turn(
        "Read the state of the subscription after this firing.",
        """timer_state = await poll_timer.state()
(timer_state["fire_count"], timer_state["status"], timer_state["source"])""",
    )
    notes = [f"Firing {ordinal} observed." for ordinal in range(1, _TIMER_FIRES + 1)]
    turns = (
        code_tool_turn("Observe without changing subscriptions.", "pass"),
        code_tool_turn(
            "Register the timer.",
            """poll_timer = await events.subscribe(
    source=events.source.timer.every(4.0, max_fires=4),
)""",
        ),
        "The timer is ready.",
        *(turn for note in notes for turn in (read_timer, note)),
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    instructions="Observe each firing of the timer.",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey("native-repeated-timer"),
            )
            assert isinstance(created, Success), created
            context = str(created.unwrap().context_id)

            async def ended(note: str) -> ContextState:
                return await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda state: any(
                        item.text == note for item in state.code_runs.notes
                    ),
                    what=f"the inference to end with {note!r}",
                )

            state = await ended("The timer is ready.")
            registration = _timer(state)
            assert registration.fire_count == 0
            subscription_id = registration.subscription.subscription_id
            for ordinal, note in enumerate(notes, 1):
                clock.move_to(_next_due(state))
                state = await ended(note)
                assert _timer(state).fire_count == ordinal

            assert all(
                run.outcome is CodeRunOutcome.SUCCEEDED
                for run in state.code_runs.settled
            )
            observed = [
                literal_eval(run.value_excerpt) for run in state.code_runs.settled[2:]
            ]
            assert [row[0] for row in observed] == list(range(1, _TIMER_FIRES + 1))
            assert [row[1] for row in observed] == ["active"] * (_TIMER_FIRES - 1) + [
                "exhausted"
            ]
            listed = await host.sdk.events.list_events(ContextId(context))
            assert isinstance(listed, Success), listed
            (event,) = [
                item for item in listed.unwrap().root if item.origin.value == "agent"
            ]
            assert all(
                row[2] == event.source.model_dump(mode="json") for row in observed
            )
            assert event.source.max_fires == _TIMER_FIRES
            assert event.source.seconds == _TIMER_INTERVAL_SECONDS
            assert event.fire_count == _TIMER_FIRES
            assert event.status.value == "exhausted"
            assert event.next_fire_at is None

            assert inference.request_count == 3 + 2 * _TIMER_FIRES
            payloads = list(inference.received_payloads)
            assert _subscriptions(payloads[0]) == _subscriptions(payloads[1]) == ()
            wake_payloads = payloads[3::2]
            live = [_subscriptions(payload) for payload in wake_payloads[:-1]]
            assert all(len(rows) == 1 for rows in live), live
            # Each wake shows the Handle with the firings it has counted so far.
            assert [rows[0].split("  # ", 1)[0] for rows in live] == [
                "poll_timer: EventSubscriptionHandle"
            ] * (_TIMER_FIRES - 1), live
            assert [
                f"status=active fire_count={ordinal} " in rows[0]
                for ordinal, rows in enumerate(live, 1)
            ] == [True] * (_TIMER_FIRES - 1), live
            (last,) = _subscriptions(wake_payloads[-1])
            assert f"status=exhausted fire_count={_TIMER_FIRES} " in last, last
            triggered = native_input_facts(inference, kinds={"event.fired"})
            assert len(triggered) == 2 * _TIMER_FIRES
            for ordinal, (first, continued) in enumerate(
                zip(triggered[::2], triggered[1::2], strict=True), 1
            ):
                assert first == continued
                fact = EventFired.model_validate(first["body"])
                assert fact.subscription_id == subscription_id
                assert isinstance(fact.source, TimerEventValue)
                assert fact.source.fire_ordinal == ordinal
                assert fact.last_firing is (ordinal == _TIMER_FIRES)
