"""Timer occurrences missed during a stop or sleep are reported to the Agent.

A real Host and Schedule service use a test-held clock. Each native inference
reads the committed event as its input, and the test inspects those requests.
Missed occurrences do not fire, do not spend a counted timer's remaining
firings, and do end a missed one-off timer.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import time

import anyio
import pytest
from helpers.context_view import ContextView
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import LaneHost, open_lane_host
from helpers.native_inference_inputs import native_input_facts
from helpers.queued_inference import (
    QueuedInferenceServer,
    code_tool_turn,
    scripted_inference,
)
from helpers.told_firing import ToldFiring, ToldMissedFirings
from perdura.abi.plugin.events import EventSubscriptionStatus
from perdura.infra.runtime.context_host import ContextHostRuntime
from perdura.infra.runtime.schedule_service import SystemScheduleClock
from perdura.kernel.context.work.records import WorkPhase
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

pytestmark = pytest.mark.anyio

_HOUR = 3600.0
_MISSED = "event.timer_missed"
_FIRED = "event.fired"


class _HeldClock:
    """The schedule clock and command time, moved only by the test."""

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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed timer subscription with an integer count and interval.",
)
def _subscribe_program(max_fires: int):
    return code_tool_turn(
        "Subscribing a timer.",
        f"""ticks = await events.subscribe(
    source=events.source.timer.every(3600.0, max_fires={max_fires!r})
)""",
    )


async def _create(host: LaneHost, key: str) -> str:
    created = await host.sdk.contexts.create(
        ContextCreateRequest(
            instructions="Keep a timer and record what it reports",
            spec=ContextCreateSpec(model_id="fake-model", mcp_servers=()),
        ),
        idempotency_key=IdempotencyKey(key),
    )
    assert isinstance(created, Success), created
    return created.unwrap().context_id


async def _settled(
    host: LaneHost, context_id: str, holds: Callable[[ContextView], bool], note: str
) -> ContextView:
    return await wait_for_context_state(
        host_server_state(host.app),
        context_id=context_id,
        predicate=lambda state: any(
            event.subscription.origin.value == "agent" for event in state.subscriptions
        )
        and holds(state)
        and any(item.text == note for item in state.notes),
        what=f"the inference to end with {note!r}",
    )


def _record(state: ContextView):
    (record,) = (
        event
        for event in state.subscriptions
        if event.subscription.origin.value == "agent"
    )
    return record


def _next_due(state: ContextView) -> float:
    record = _record(state)
    (pending,) = (
        schedule
        for schedule in state.waiting_timers
        if schedule.subscription.subscription_id == record.subscription.subscription_id
    )
    return float(pending.due_at)


def _timer_facts(
    inference: QueuedInferenceServer,
) -> list[ToldFiring | ToldMissedFirings]:
    return [
        ToldFiring.model_validate(fact["body"])
        if fact["kind"] == _FIRED
        else ToldMissedFirings.model_validate(fact["body"])
        for fact in native_input_facts(inference, kinds={_MISSED, _FIRED})
    ]


def _told_at(instant: float) -> datetime:
    """An instant as an input states it, to the second."""

    return datetime.fromtimestamp(int(instant), UTC)


def _ordinal(fact: ToldFiring) -> int:
    ordinal = fact.event["fire_ordinal"]
    assert isinstance(ordinal, int)
    return ordinal


@pytest.mark.parametrize("interruption", ["restart", "sleep"])
async def test_firings_missed_across_a_stop_or_sleep_are_told_once_and_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: str
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    turns = (
        _subscribe_program(5),
        "The timer is ready.",
        "The first firing reached me.",
        "The missed firings reached me.",
        "The second firing reached me.",
    )

    async def told_then_fired(host: LaneHost) -> None:
        missed = await _settled(
            host, context_id, lambda _: True, "The missed firings reached me."
        )
        assert _record(missed).fire_count == 1
        assert _record(missed).status is EventSubscriptionStatus.ACTIVE
        assert _next_due(missed) == pytest.approx(first_due + 3 * _HOUR)
        clock.move_to(_next_due(missed))
        finished = await _settled(
            host, context_id, lambda _: True, "The second firing reached me."
        )
        assert _record(finished).fire_count == 2

    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            context_id = await _create(host, f"missed-{interruption}")
            state = await _settled(
                host, context_id, lambda _: True, "The timer is ready."
            )
            subscription = _record(state).subscription.subscription_id
            first_due = _next_due(state)
            clock.move_to(first_due)
            await _settled(
                host,
                context_id,
                lambda state: _record(state).fire_count == 1,
                "The first firing reached me.",
            )
            if interruption == "sleep":
                clock.move_to(first_due + 2 * _HOUR + _HOUR / 2)
                await told_then_fired(host)
        if interruption == "restart":
            clock.move_to(first_due + 2 * _HOUR + _HOUR / 2)
            async with open_lane_host(store_root) as host:
                await told_then_fired(host)
        facts = _timer_facts(inference)

    first, notice, second = facts
    assert all(fact.subscription_id == subscription for fact in facts)
    assert {fact.subscription for fact in facts} == {"ticks"}
    assert isinstance(first, ToldFiring) and _ordinal(first) == 1
    assert isinstance(notice, ToldMissedFirings)
    assert notice.missed_firings == 2
    assert notice.first_missed_at == _told_at(first_due + _HOUR)
    assert notice.last_missed_at == _told_at(first_due + 2 * _HOUR)
    assert notice.next_fire_at == _told_at(first_due + 3 * _HOUR)
    assert isinstance(second, ToldFiring) and _ordinal(second) == 2


async def test_a_counted_timer_spends_no_count_on_missed_firings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    turns = (
        _subscribe_program(2),
        "The timer is ready.",
        "The missed firings reached me.",
        "The first firing reached me.",
        "The last firing reached me.",
    )
    async with scripted_inference(store_root, monkeypatch, turns) as inference:
        async with open_lane_host(store_root) as host:
            context_id = await _create(host, "missed-counted")
            state = await _settled(
                host, context_id, lambda _: True, "The timer is ready."
            )
            subscription = _record(state).subscription.subscription_id
            first_due = _next_due(state)
            clock.move_to(first_due + 3 * _HOUR + _HOUR / 2)
            missed = await _settled(
                host, context_id, lambda _: True, "The missed firings reached me."
            )
            assert _record(missed).fire_count == 0
            assert _record(missed).status is EventSubscriptionStatus.ACTIVE
            for ordinal, note in (
                (1, "The first firing reached me."),
                (2, "The last firing reached me."),
            ):
                clock.move_to(_next_due(missed))
                missed = await _settled(
                    host,
                    context_id,
                    lambda state, ordinal=ordinal: _record(state).fire_count == ordinal,
                    note,
                )
            assert _record(missed).status is EventSubscriptionStatus.EXHAUSTED
            facts = _timer_facts(inference)

    notice, first, last = facts
    assert all(fact.subscription_id == subscription for fact in facts)
    assert {fact.subscription for fact in facts} == {"ticks"}
    assert isinstance(notice, ToldMissedFirings)
    assert notice.missed_firings == 2
    assert notice.first_missed_at == _told_at(first_due)
    assert notice.last_missed_at == _told_at(first_due + _HOUR)
    assert notice.next_fire_at == _told_at(first_due + 4 * _HOUR)
    assert isinstance(first, ToldFiring) and isinstance(last, ToldFiring)
    assert [_ordinal(first), _ordinal(last)] == [1, 2]
    assert [fact.subscription_ended for fact in facts] == [False, False, True]


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Emit a fixed program waiting on a one-off timer at one numeric instant; it launches nothing.",
)
def _one_off_wait_program(fire_at: float):
    return code_tool_turn(
        "Waiting on a one-off timer.",
        f"""import asyncio
finished = asyncio.Event()
ticks = await events.subscribe(
    source=events.source.timer.at({fire_at!r}),
)
item = await work.create("Wait for the hour", refs=[], done_when="the hour has come")
await finished.wait()""",
        background=True,
        notify="never",
    )


async def test_a_waited_one_off_timer_that_passed_is_told_instead_of_fired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store_root = tmp_path / "instance"
    clock = _HeldClock(monkeypatch)
    fire_at = float(clock.now) + _HOUR
    async with scripted_inference(
        store_root,
        monkeypatch,
        (
            _one_off_wait_program(fire_at),
            "Waiting for the hour.",
            code_tool_turn(
                "The waited hour passed.",
                "await item.complete(result='The hour passed.')\nfinished.set()",
            ),
            "The wait has ended.",
        ),
    ) as inference:
        async with open_lane_host(store_root) as host:
            context_id = await _create(host, "missed-one-off")
            waiting = await _settled(
                host,
                context_id,
                lambda state: any(
                    item.phase is WorkPhase.ACTIVE for item in state.work_items
                ),
                "Waiting for the hour.",
            )
            subscription = _record(waiting).subscription.subscription_id
            clock.move_to(fire_at + 2 * _HOUR)
            completed = await _settled(
                host,
                context_id,
                lambda state: len(state.code_run_ends) == 2
                and all(item.phase is WorkPhase.COMPLETED for item in state.work_items),
                "The wait has ended.",
            )
            assert _record(completed).fire_count == 0
            assert _record(completed).status is EventSubscriptionStatus.EXHAUSTED
            # The code call and its result return to the same inference,
            # so both requests carry its one original timer input.
            first, continued = native_input_facts(inference, kinds={_MISSED, _FIRED})
            assert first == continued
            assert inference.request_count == 4
            (ending_note,) = [
                note for note in completed.notes if note.text == "The wait has ended."
            ]
            assert str(ending_note.input_message_id) == first["message_id"]
            notice = ToldMissedFirings.model_validate(first["body"])

    assert notice.subscription_id == subscription
    assert notice.missed_firings == 1
    assert notice.first_missed_at == _told_at(fire_at)
    assert notice.next_fire_at is None
    assert notice.subscription_ended
