"""Behavior contract for the structured nearest-deadline schedule service."""

from __future__ import annotations

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.infra.runtime import schedule_service
from perdura.infra.runtime.schedule_service import (
    ScheduleAdvanceSignal,
    ScheduleService,
)
from perdura.primitive.identities import ContextId, LogPosition, OccurredAt


class _Reconciler:
    def __init__(self, due_at: OccurredAt | None) -> None:
        self.due_at = due_at
        self.calls: list[ContextId] = []

    async def reconcile(self, context_id: ContextId) -> OccurredAt | None:
        self.calls.append(context_id)
        return self.due_at


class _Clock:
    def __init__(self) -> None:
        self.waits: list[OccurredAt] = []
        self._events: dict[OccurredAt, anyio.Event] = {}

    async def wait_until(self, due_at: OccurredAt) -> None:
        self.waits.append(due_at)
        event = self._events.setdefault(due_at, anyio.Event())
        await event.wait()

    def elapse(self, due_at: OccurredAt) -> None:
        self._events[due_at].set()


async def _wait_for_count(values: list[object], expected: int) -> None:
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        while len(values) < expected:
            await anyio.lowlevel.checkpoint()


@pytest.mark.anyio
async def test_log_advance_cancels_prior_wait_and_recomputes_earlier_due() -> None:
    signal = ScheduleAdvanceSignal()
    reconciler = _Reconciler(OccurredAt(20.0))
    clock = _Clock()
    service = ScheduleService(
        context_id=ContextId("context-1"),
        signal=signal,
        reconciler=reconciler,
        clock=clock,
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(service.run)
        await _wait_for_count(clock.waits, 1)
        reconciler.due_at = OccurredAt(5.0)
        signal.publish(LogPosition(2))
        await _wait_for_count(clock.waits, 2)
        await signal.aclose()

    assert clock.waits == [OccurredAt(20.0), OccurredAt(5.0)]


@pytest.mark.anyio
async def test_duplicate_notifications_coalesce_and_shutdown_cancels_wait() -> None:
    signal = ScheduleAdvanceSignal()
    reconciler = _Reconciler(OccurredAt(20.0))
    clock = _Clock()
    service = ScheduleService(
        context_id=ContextId("context-1"),
        signal=signal,
        reconciler=reconciler,
        clock=clock,
    )

    signal.publish(LogPosition(1))
    signal.publish(LogPosition(2))
    async with anyio.create_task_group() as task_group:
        task_group.start_soon(service.run)
        await _wait_for_count(reconciler.calls, 2)
        await signal.aclose()

    assert len(reconciler.calls) == 2


@pytest.mark.anyio
async def test_startup_arms_replayed_nearest_deadline_and_fires_on_elapsed() -> None:
    signal = ScheduleAdvanceSignal()
    reconciler = _Reconciler(OccurredAt(10.0))
    clock = _Clock()
    service = ScheduleService(
        context_id=ContextId("context-1"),
        signal=signal,
        reconciler=reconciler,
        clock=clock,
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(service.run)
        await _wait_for_count(clock.waits, 1)
        reconciler.due_at = None
        clock.elapse(OccurredAt(10.0))
        await _wait_for_count(reconciler.calls, 2)
        await signal.aclose()

    assert reconciler.calls == [ContextId("context-1"), ContextId("context-1")]


class _SuspendingMachine:
    """A wall clock and a sleep that the machine's own sleep separates.

    A sleep of `seconds` moves the wall clock by those seconds, as it does on a
    machine that stays awake, plus whatever is queued in `suspended_seconds`:
    the time the machine then spends asleep, which the wall clock counts and
    the monotonic clock under the real `anyio.sleep` does not.
    """

    def __init__(
        self, *, now: float, suspended_seconds: tuple[float, ...] = ()
    ) -> None:
        self.now = now
        self.sleeps: list[float] = []
        self._suspended_seconds = list(suspended_seconds)

    def time(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds
        if self._suspended_seconds:
            self.now += self._suspended_seconds.pop(0)


def _on(monkeypatch: pytest.MonkeyPatch, machine: _SuspendingMachine) -> None:
    monkeypatch.setattr(schedule_service, "time", machine)
    monkeypatch.setattr(schedule_service.anyio, "sleep", machine.sleep)


_MOST_LATE_SECONDS = 60.0


@pytest.mark.anyio
async def test_a_due_time_passed_during_machine_sleep_is_noticed_within_the_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The machine sleeps for two hours inside the wait for a due time an hour away."""

    machine = _SuspendingMachine(now=1000.0, suspended_seconds=(7200.0,))
    _on(monkeypatch, machine)
    due_at = machine.now + 3600.0

    await schedule_service.SystemScheduleClock().wait_until(OccurredAt(due_at))

    # The first bounded sleep is what the machine slept through, and the wait
    # ends at the recheck following it rather than an hour of monotonic time on.
    assert len(machine.sleeps) == 1
    assert machine.sleeps[0] <= _MOST_LATE_SECONDS
    assert machine.now >= due_at


@pytest.mark.anyio
async def test_a_wait_on_an_awake_machine_ends_at_its_due_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine = _SuspendingMachine(now=1000.0)
    _on(monkeypatch, machine)
    due_at = machine.now + 150.0

    await schedule_service.SystemScheduleClock().wait_until(OccurredAt(due_at))

    assert machine.now == due_at
    assert max(machine.sleeps) <= _MOST_LATE_SECONDS


@pytest.mark.anyio
async def test_a_wait_never_returns_before_its_due_time_when_sleeps_end_early(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sleep ending early, or a wall clock set back, only makes it sleep again."""

    machine = _SuspendingMachine(now=1000.0, suspended_seconds=(-30.0, -5.0))
    _on(monkeypatch, machine)
    due_at = machine.now + 45.0

    await schedule_service.SystemScheduleClock().wait_until(OccurredAt(due_at))

    assert machine.now >= due_at
    assert len(machine.sleeps) == 3


@pytest.mark.anyio
async def test_a_due_time_already_past_does_not_sleep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine = _SuspendingMachine(now=1000.0)
    _on(monkeypatch, machine)

    await schedule_service.SystemScheduleClock().wait_until(OccurredAt(999.0))

    assert machine.sleeps == []
