"""A counted timer subscription tells its Agent when it has used its last firing.

A real Host, sandbox and Schedule service run the timers; the Agent's turns are
scripted. The schedule clock stays at the instant the test holds until the test
moves it, and every command time is that instant, so no firing can come before
the Agent's cancellation does, however long its Step takes. The Agent
subscribes a counted timer and a second one it cancels at once, then parks; the
test then moves the clock past the counted timer's last firing time. Each woken
Step records the mailbox items about its own subscriptions and returns once the
counted timer's last firing has arrived, however the Host groups the firings
into Steps. The items are read as the Agent reads them, by kind and gist values.

Scenarios:
- a message action: the notice of the last firing says the subscription ended,
  and no earlier one does;
- a scheduled shell action whose every run exits 0: the last run is reported,
  saying the subscription ended;
- in both, the subscription the Agent cancelled produces no notice at all.
"""

from __future__ import annotations

from pathlib import Path
from time import time

import anyio
import pytest
from helpers.context_completion import wait_for_context_completion
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.plugin.events import (
    EventSubscriptionOrigin,
    EventSubscriptionStatus,
)
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.events.models import EventSubscriptionRecord
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId as RuntimeContextId
from perdura.primitive.identities import OccurredAt
from perdura.sdk import (
    ContextCreateRequest,
    ContextCreateSpec,
    ContextExecutionStatus,
    ContextId,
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
_ACTIONS = {
    "msg": 'events.action.msg(text="tick")',
    "spawn": 'events.action.spawn(["true"])',
}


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
    reason="Emit a fixed events.subscribe program choosing one of two literal actions; the only shell command is the literal `true`, run by the subscription.",
)
def _subscribe_program(action: str):
    return execute_python_turn(
        "Subscribing a counted timer and one I cancel, then parking.",
        f"""ticks = await events.subscribe(
    source=events.source.timer.every({_INTERVAL}, max_fires={_FIRES}),
    action={_ACTIONS[action]},
)
other = await events.subscribe(
    source=events.source.timer.every({_INTERVAL}, max_fires={_FIRES}),
    action={_ACTIONS[action]},
)
await other.unsubscribe()
FIRES = {_FIRES}
seen = []
await suspend()""",
    )


_RECORD_PROGRAM = execute_python_turn(
    "Recording what my subscriptions reported.",
    """import json
from pathlib import Path

watched = {ticks.subscription_id, other.subscription_id}
seen.extend(
    {"name": item.meta["name"], "gist": item.gist}
    for item in me.mailbox[me.step]
    if isinstance(item.gist, dict) and item.gist.get("subscription_id") in watched
)
(Path(me.agentdir) / f"step-report-{me.step}.json").write_text(
    json.dumps({"seen": seen, "ticks": ticks.subscription_id, "other": other.subscription_id}),
    encoding="utf-8",
)
firings = [entry for entry in seen if entry["name"] == "event.fired"]
if not (
    any(entry["gist"].get("subscription_ended") for entry in seen)
    or len(firings) >= FIRES
):
    await suspend()
return 'collected'""",
)


def _agent_subscriptions(state: ContextState) -> list[EventSubscriptionRecord]:
    return [
        record
        for record in state.events.subscriptions
        if record.subscription.origin is EventSubscriptionOrigin.AGENT
    ]


def _parked_with_one_cancelled(state: ContextState) -> bool:
    """Step 0 has ended: one subscription is cancelled, the counted one waits."""

    return (
        sorted(record.status for record in _agent_subscriptions(state))
        == sorted((EventSubscriptionStatus.ACTIVE, EventSubscriptionStatus.CANCELLED))
        and not state.has_active_step()
    )


def _last_firing_time(state: ContextState) -> float:
    """The counted timer's next due time plus the intervals of its other firings."""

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
    return float(pending.due_at) + _INTERVAL * (_FIRES - 1)


@pytest.mark.parametrize("action", sorted(_ACTIONS))
async def test_a_counted_timer_reports_its_end_and_a_cancelled_one_stays_quiet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    # One recording turn for each firing: the most Steps the firings can wake.
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_subscribe_program(action), *(_RECORD_PROGRAM,) * _FIRES),
    ):
        async with open_lane_host(store_root) as host:
            created = await host.sdk.contexts.create(
                ContextCreateRequest(
                    goal="Run a counted timer and collect what it reports",
                    spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
                ),
                idempotency_key=IdempotencyKey(f"counted-timer-{action}"),
            )
            assert isinstance(created, Success), created
            context_id = created.unwrap().context_id
            parked = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=_parked_with_one_cancelled,
                what="the Agent to cancel one timer and park",
            )
            clock.move_to(_last_firing_time(parked))
            finished = await wait_for_context_completion(
                host.sdk, ContextId(context_id)
            )
            assert isinstance(finished, Success), finished
            assert finished.unwrap().execution_status is ContextExecutionStatus.IDLE, (
                finished.unwrap().execution_error
            )
            report = await read_written_json_object(
                store_root,
                RuntimeContextId(context_id),
                context="counted timer report",
            )

    seen = report["seen"]
    assert isinstance(seen, list), report
    gists = [entry["gist"] for entry in seen]
    assert all(gist["subscription_id"] == report["ticks"] for gist in gists), gists
    ended = [gist for gist in gists if gist.get("subscription_ended")]
    assert len(ended) == 1, gists
    if action == "msg":
        assert [gist["event"]["fire_ordinal"] for gist in gists] == list(
            range(1, _FIRES + 1)
        )
        assert ended[0]["event"]["fire_ordinal"] == _FIRES
    else:
        assert ended[0]["result"]["exit_code"] == 0
        assert ended[0]["subscription"]
