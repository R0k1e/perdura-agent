"""Timer firings missed while the Host was stopped or the computer slept are told.

A real Host and Schedule service run the timers; the Agent's turns are
scripted. The schedule clock is the one the neighbouring timer tests move: it
stays at the instant the test holds until the test moves it, and every command
time is that instant. Moving it across several firing times with no firing in
between is a sleep; moving it while the Host is stopped and then reopening is
a stop. Each woken Step records the mailbox items about its subscription, as
the Agent reads them, by kind and gist values.

Scenarios:
- an interval timer that fired once misses two firing times across a restart
  and across a sleep: none of them fires, its owner is told once which
  subscription missed how many firings over which period, and the next
  regular time fires as the second firing;
- a counted timer misses more firing times than it has firings: the notice
  counts only the firings it had left, and both still fire afterwards, the
  last one ending the subscription;
- a scheduled shell timer misses its firing times across a restart: no shell
  runs and its owner is still told;
- a one-off timer an Agent waits on passes during a sleep: it never fires, and
  the notice that it was missed ends the subscription and the wait.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.queued_inference import execute_python_turn, scripted_inference
from helpers.tool_sandbox_lane_support import read_written_json_object
from perdura.abi.execution.syscall import EventOperationOrigin
from perdura.abi.plugin.events import EventSubscriptionStatus
from perdura.infra.persistence.context.layout import context_workspace_root
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import ContextId as RuntimeContextId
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

_HOUR = 3600.0
_MISSED = "event.timer_missed"
_FIRED = "event.fired"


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


def _record_program(done: str, finish: str = "") -> object:
    """Record this Step's items about the subscription; return once `done` holds."""

    return execute_python_turn(
        "Recording what my subscription reported.",
        f"""import json
from pathlib import Path

seen.extend(
    {{"name": item.meta["name"], "gist": item.gist}}
    for item in me.mailbox[me.step]
    if isinstance(item.gist, dict)
    and item.gist.get("subscription_id") == ticks.subscription_id
)
(Path(me.agentdir) / f"step-report-{{me.step}}.json").write_text(
    json.dumps({{"seen": seen, "ticks": ticks.subscription_id}}),
    encoding="utf-8",
)
if not ({done}):
    await suspend()
{finish}
return 'recorded'""",
    )


def _subscribe_program(source: str, action: str) -> object:
    return execute_python_turn(
        "Subscribing a timer and parking.",
        f"""ticks = await events.subscribe(source={source}, action={action})
seen = []
await suspend()""",
    )


_TICK = 'events.action.msg(text="tick")'


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            goal="Keep a timer and record what it reports",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return created.unwrap().context_id


async def _settled(
    host: LaneHost, context_id: str, holds: Callable[[ContextState], bool], what: str
) -> ContextState:
    """Wait until `holds` and every Step so far has ended or parked."""

    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: any(
            event.subscription.origin.value == "agent"
            for event in state.events.subscriptions
        )
        and holds(state)
        and not state.has_active_step(),
        what=what,
    )


def _record(state: ContextState):
    (record,) = (
        event
        for event in state.events.subscriptions
        if event.subscription.origin.value == "agent"
    )
    return record


def _next_due(state: ContextState) -> float:
    record = _record(state)
    (pending,) = (
        schedule
        for schedule in state.schedules.pending()
        if getattr(schedule.target, "subscription_id", None)
        == record.subscription.subscription_id
    )
    return float(pending.due_at)


def _instant(text: object) -> float:
    assert isinstance(text, str), text
    return datetime.fromisoformat(text).timestamp()


async def _report(store_root: Path, context_id: str) -> list[dict]:
    report = await read_written_json_object(
        store_root, RuntimeContextId(context_id), context="missed timer report"
    )
    seen = report["seen"]
    assert isinstance(seen, list), report
    entries = [entry for entry in seen if isinstance(entry, dict)]
    assert len(entries) == len(seen), report
    assert all(entry["gist"]["subscription_id"] == report["ticks"] for entry in entries)
    return entries


@pytest.mark.parametrize("interruption", ["restart", "sleep"])
async def test_firings_missed_across_a_stop_or_sleep_are_told_once_and_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    turns = (
        _subscribe_program("events.source.timer.every(3600.0, max_fires=5)", _TICK),
        *(_record_program('sum(e["name"] == "event.fired" for e in seen) >= 2'),) * 3,
    )

    async def told_then_fired(host: LaneHost) -> list[dict]:
        missed = await _settled(
            host,
            context_id,
            lambda state: state.next_step_seq() == 3,
            "the missed firings to be told",
        )
        assert _record(missed).fire_count == 1
        assert _record(missed).status is EventSubscriptionStatus.ACTIVE
        assert _next_due(missed) == pytest.approx(first_due + 3 * _HOUR)
        clock.move_to(_next_due(missed))
        finished = await wait_for_context_state(
            host_server_state(host.app),
            context_id=context_id,
            predicate=lambda state: state.record.goal_outcome is not None,
            what="the next regular firing and the Step it wakes",
        )
        assert _record(finished).fire_count == 2
        return await _report(store_root, context_id)

    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            context_id = await _create(host, f"missed-{interruption}")
            state = await _settled(
                host, context_id, lambda _: True, "the timer to park"
            )
            first_due = _next_due(state)
            clock.move_to(first_due)
            await _settled(
                host,
                context_id,
                lambda state: _record(state).fire_count == 1
                and state.next_step_seq() == 2,
                "the first firing and its parked Step",
            )
            if interruption == "sleep":
                clock.move_to(first_due + 2 * _HOUR + _HOUR / 2)
                seen = await told_then_fired(host)
        if interruption == "restart":
            clock.move_to(first_due + 2 * _HOUR + _HOUR / 2)
            async with open_lane_host(store_root) as host:
                seen = await told_then_fired(host)

    assert [entry["name"] for entry in seen] == [_FIRED, _MISSED, _FIRED]
    first, notice, second = (entry["gist"] for entry in seen)
    assert first["event"]["fire_ordinal"] == 1
    assert notice["missed_firings"] == 2
    assert _instant(notice["first_missed_at"]) == pytest.approx(first_due + _HOUR)
    assert _instant(notice["last_missed_at"]) == pytest.approx(first_due + 2 * _HOUR)
    assert _instant(notice["next_fire_at"]) == pytest.approx(first_due + 3 * _HOUR)
    assert "subscription_ended" not in notice
    assert second["event"]["fire_ordinal"] == 2


async def test_a_counted_timer_spends_no_count_on_missed_firings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    turns = (
        _subscribe_program("events.source.timer.every(3600.0, max_fires=2)", _TICK),
        *(_record_program('any(e["gist"].get("subscription_ended") for e in seen)'),)
        * 3,
    )
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            context_id = await _create(host, "missed-counted")
            state = await _settled(
                host, context_id, lambda _: True, "the timer to park"
            )
            first_due = _next_due(state)
            clock.move_to(first_due + 3 * _HOUR + _HOUR / 2)
            missed = await _settled(
                host,
                context_id,
                lambda state: state.next_step_seq() == 2,
                "the missed firings to be told",
            )
            assert _record(missed).fire_count == 0
            assert _record(missed).status is EventSubscriptionStatus.ACTIVE
            for ordinal in (1, 2):
                clock.move_to(_next_due(missed))
                missed = await _settled(
                    host,
                    context_id,
                    lambda state, ordinal=ordinal: _record(state).fire_count == ordinal
                    and state.next_step_seq() == 2 + ordinal,
                    "a regular firing after the missed ones",
                )
            assert _record(missed).status is EventSubscriptionStatus.EXHAUSTED
            seen = await _report(store_root, context_id)

    assert [entry["name"] for entry in seen] == [_MISSED, _FIRED, _FIRED]
    notice, first, last = (entry["gist"] for entry in seen)
    assert notice["missed_firings"] == 2
    assert _instant(notice["first_missed_at"]) == pytest.approx(first_due)
    assert _instant(notice["last_missed_at"]) == pytest.approx(first_due + _HOUR)
    assert _instant(notice["next_fire_at"]) == pytest.approx(first_due + 4 * _HOUR)
    assert [first["event"]["fire_ordinal"], last["event"]["fire_ordinal"]] == [1, 2]
    assert last.get("subscription_ended") is True


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed events.subscribe program whose scheduled shell action appends one literal byte to a workspace file.",
)
def _spawn_subscribe_program():
    return _subscribe_program(
        "events.source.timer.every(3600.0, max_fires=3)",
        'events.action.spawn(["bash", "-c", "printf x >> missed-marker.txt"])',
    )


async def test_a_scheduled_shell_runs_none_of_its_missed_firings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    turns = (_spawn_subscribe_program(), _record_program("seen"))
    async with scripted_inference(store_root, monkeypatch, turns):
        async with open_lane_host(store_root) as host:
            context_id = await _create(host, "missed-spawn")
            state = await _settled(
                host, context_id, lambda _: True, "the timer to park"
            )
            first_due = _next_due(state)
        clock.move_to(first_due + _HOUR + _HOUR / 2)
        async with open_lane_host(store_root) as host:
            finished = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="the missed firings to be told",
            )
            assert _record(finished).fire_count == 0
            assert _record(finished).status is EventSubscriptionStatus.ACTIVE
            assert not any(
                isinstance(operation.origin, EventOperationOrigin)
                for operation in finished.operations.operations
            )
            seen = await _report(store_root, context_id)

    marker = (
        context_workspace_root(store_root, RuntimeContextId(context_id))
        / "missed-marker.txt"
    )
    assert not marker.exists()
    assert [entry["name"] for entry in seen] == [_MISSED]
    assert seen[0]["gist"]["missed_firings"] == 2
    assert _instant(seen[0]["gist"]["next_fire_at"]) == pytest.approx(
        first_due + 2 * _HOUR
    )


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed program waiting on a one-off timer at one numeric instant; it launches nothing.",
)
def _one_off_wait_program(fire_at: float):
    return execute_python_turn(
        "Waiting on a one-off timer.",
        f"""ticks = await events.subscribe(
    source=events.source.timer.at({fire_at!r}),
    action=events.action.msg(text="at the hour"),
)
seen = []
item = await work.create("Wait for the hour", refs=[], done_when="the hour has come")
await item.start()
await item.wait(ticks)
await suspend()""",
    )


async def test_a_waited_one_off_timer_that_passed_is_told_instead_of_fired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    fire_at = float(clock.now) + _HOUR
    subscribe = _one_off_wait_program(fire_at)
    async with scripted_inference(
        store_root,
        monkeypatch,
        (subscribe, _record_program("seen", "await item.complete()")),
    ):
        async with open_lane_host(store_root) as host:
            context_id = await _create(host, "missed-one-off")
            waiting = await _settled(
                host, context_id, lambda _: True, "the wait to park"
            )
            assert any(item.active_wait is not None for item in waiting.work.items)
            clock.move_to(fire_at + 2 * _HOUR)
            finished = await wait_for_context_state(
                host_server_state(host.app),
                context_id=context_id,
                predicate=lambda state: state.record.goal_outcome is not None,
                what="the missed one-off timer to be told",
            )
            assert _record(finished).fire_count == 0
            assert _record(finished).status is EventSubscriptionStatus.EXHAUSTED
            assert all(item.active_wait is None for item in finished.work.items)
            seen = await _report(store_root, context_id)

    assert [entry["name"] for entry in seen] == [_MISSED]
    notice = seen[0]["gist"]
    assert notice["missed_firings"] == 1
    assert _instant(notice["first_missed_at"]) == pytest.approx(fire_at)
    assert notice["subscription_ended"] is True
    assert "next_fire_at" not in notice
