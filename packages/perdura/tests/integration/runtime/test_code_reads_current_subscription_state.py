"""A native subscription Handle reads the current state of its owned object."""

from ast import literal_eval
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.plugin.events import EventSubscriptionOrigin, EventSubscriptionStatus
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.primitive.identities import OccurredAt
from perdura.sdk import ContextCreateRequest, ContextCreateSpec, IdempotencyKey
from returns.result import Success

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = pytest.mark.anyio


class _HeldClock:
    """Move time only once the preceding inference has ended."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.now = OccurredAt(time())
        self._changed = anyio.Event()
        clock = self

        async def wait_until(_clock: SystemScheduleClock, due_at: OccurredAt) -> None:
            while clock.now < due_at:
                await clock._changed.wait()

        monkeypatch.setattr(SystemScheduleClock, "wait_until", wait_until)
        monkeypatch.setattr(ContextHostRuntime, "command_time", lambda _: clock.now)

    def move_to(self, instant: float) -> None:
        self.now = OccurredAt(instant)
        previous, self._changed = self._changed, anyio.Event()
        previous.set()


_REGISTER = code_tool_turn(
    "Register two timers and cancel one.",
    """ticks = await events.subscribe(events.source.timer.every(4.0, max_fires=2))
cancelled = await events.subscribe(events.source.timer.every(4.0, max_fires=2))
await cancelled.unsubscribe()
first_state = await ticks.state()
cancelled_state = await cancelled.state()
(first_state["fire_count"], first_state["status"], cancelled_state["status"])""",
)

_READ = code_tool_turn(
    "Read the retained Handle and resolve the same subscription by its id.",
    """current = await ticks.state()
reopened = await me.get(ticks.subscription_id).state()
other = await me.get(cancelled.subscription_id).state()
(
    current["fire_count"],
    current["status"],
    reopened["fire_count"],
    reopened["status"],
    current["source"] == reopened["source"],
    other["status"],
)""",
)


async def _create(host: LaneHost, label: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions=label,
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(label),
    )
    assert isinstance(created, Success), created
    return str(created.unwrap().context_id)


async def _ended(host: LaneHost, context: str, note: str) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context,
        predicate=lambda state: any(item.text == note for item in state.notes),
        what=f"the inference to end with {note!r}",
    )


def _next_due(state: ContextView) -> float:
    (record,) = [
        item
        for item in state.agent_subscriptions
        if item.status is EventSubscriptionStatus.ACTIVE
    ]
    (pending,) = [
        schedule
        for schedule in state.waiting_timers
        if schedule.subscription.subscription_id == record.subscription.subscription_id
    ]
    return float(pending.due_at)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Insert the repr-quoted subscription ID into a fixed cross-Context lookup.",
)
def _foreign_read(subscription_id: str):
    return code_tool_turn(
        "Try a subscription held by another Context.",
        f"""try:
    me.get({subscription_id!r})
    reachable = True
except Exception:
    reachable = False
reachable""",
    )


async def test_a_native_subscription_handle_reads_current_committed_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = _HeldClock(monkeypatch)
    turns = (
        _REGISTER,
        "The timers are registered.",
        _READ,
        "The first firing is read.",
        _READ,
        "The last firing is read.",
    )
    async with scripted_inference(tmp_path, monkeypatch, turns) as inference:
        async with open_lane_host(tmp_path) as host:
            owner = await _create(host, "Read owned subscription state")
            registered = await _ended(host, owner, "The timers are registered.")
            (watch,) = (
                item
                for item in registered.subscriptions
                if item.subscription.origin is EventSubscriptionOrigin.RUNTIME
            )
            (timer,) = [
                item
                for item in registered.agent_subscriptions
                if item.status is EventSubscriptionStatus.ACTIVE
            ]
            for note in ("The first firing is read.", "The last firing is read."):
                clock.move_to(_next_due(registered))
                registered = await _ended(host, owner, note)

            stored = registered.subscription(timer.subscription.subscription_id)
            assert registered.subscription(watch.subscription.subscription_id) == watch
            assert stored.fire_count == 2
            assert stored.status is EventSubscriptionStatus.EXHAUSTED
            runs = registered.code_run_ends
            assert all(run.outcome is CodeRunOutcome.SUCCEEDED for run in runs), [
                (run.outcome, run.traceback) for run in runs
            ]
            assert [literal_eval(run.value_excerpt) for run in runs] == [
                (0, "active", "cancelled"),
                (1, "active", 1, "active", True, "cancelled"),
                (2, "exhausted", 2, "exhausted", True, "cancelled"),
            ]

            inference.load(
                (
                    _foreign_read(str(timer.subscription.subscription_id)),
                    "The foreign subscription is not available.",
                )
            )
            stranger = await _create(host, "Try another Context's subscription")
            refused = await _ended(
                host, stranger, "The foreign subscription is not available."
            )
            (probe,) = refused.code_run_ends
            assert probe.outcome is CodeRunOutcome.SUCCEEDED
            assert probe.value_excerpt == "False"
