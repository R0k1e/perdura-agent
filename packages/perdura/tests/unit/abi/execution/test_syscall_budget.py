"""What one Step allows one syscall is stated once, as one function of it.

SYSCALL-GUARD-001-ONE-AUTHORITY. These are value contracts over
`SyscallBudget`: what a class allows, what the reserve keeps back, and when a
call is too late to be run and reported at all.
"""

from __future__ import annotations

import math

import anyio
import pytest
from hypothesis import given
from hypothesis import strategies as st
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.syscall_budget import (
    MIN_SECONDS,
    RESERVE_SECONDS,
    SyscallBudget,
    SyscallCeiling,
    operation_limit_seconds,
    outside_the_syscall_ceiling,
    outside_the_syscall_ceiling_for_a_person,
    starting_under_the_syscall_ceiling,
    syscall_ceiling,
)

_NOW = 1_000.0


def _budget(remaining_seconds: float, ceiling: SyscallCeiling) -> SyscallBudget:
    return SyscallBudget.at(LocalDeadline(_NOW + remaining_seconds), ceiling, _NOW)


def test_every_class_states_its_own_ceiling_and_step_states_none() -> None:
    assert SyscallCeiling.LOCAL.seconds is None
    assert SyscallCeiling.INLINE.seconds == 1.0
    assert SyscallCeiling.SETTLE.seconds == 5.0
    assert SyscallCeiling.EXTERNAL.seconds == 20.0
    assert SyscallCeiling.STEP.seconds is None


def test_a_call_ends_at_the_first_stated_of_its_three_limits() -> None:
    settle = SyscallCeiling.SETTLE
    assert operation_limit_seconds(settle) == 5.0
    assert operation_limit_seconds(settle, setting=30.0) == 30.0
    assert operation_limit_seconds(settle, setting=2.0) == 2.0
    assert operation_limit_seconds(settle, stated=8.0, setting=30.0) == 8.0
    assert operation_limit_seconds(settle, stated=0.1) == MIN_SECONDS
    assert operation_limit_seconds(settle, setting=0.1) == MIN_SECONDS


def test_the_setting_never_bounds_a_call_that_carries_no_wall_clock() -> None:
    for ceiling in (SyscallCeiling.LOCAL, SyscallCeiling.STEP):
        assert operation_limit_seconds(ceiling, setting=2.0) is None
        assert operation_limit_seconds(ceiling, stated=3.0) == 3.0


def test_the_budget_states_the_limit_it_was_given() -> None:
    idle = LocalDeadline.idle_only()
    budget = SyscallBudget.at(idle, SyscallCeiling.SETTLE, _NOW, setting=2.0)
    assert (budget.allowed_seconds, budget.limit_seconds) == (2.0, 2.0)
    assert budget.stated_ceiling_seconds == 2
    default = SyscallBudget.at(idle, SyscallCeiling.SETTLE, _NOW)
    assert (default.allowed_seconds, default.limit_seconds) == (5.0, None)


def test_a_class_ceiling_bounds_a_step_that_has_more_time_than_it() -> None:
    assert _budget(30.0, SyscallCeiling.INLINE).allowed_seconds == 1.0
    assert _budget(30.0, SyscallCeiling.SETTLE).allowed_seconds == 5.0
    assert _budget(30.0, SyscallCeiling.EXTERNAL).allowed_seconds == 20.0


def test_the_step_bounds_a_class_that_asks_for_more_than_it_has() -> None:
    twelve = _budget(12.0, SyscallCeiling.EXTERNAL)
    assert twelve.allowed_seconds == 12.0 - RESERVE_SECONDS
    assert not twelve.refused


def test_the_step_class_is_what_the_step_allows() -> None:
    assert _budget(30.0, SyscallCeiling.STEP).allowed_seconds == 30.0 - RESERVE_SECONDS


def test_local_work_is_bounded_by_what_the_step_has_available() -> None:
    local = _budget(30.0, SyscallCeiling.LOCAL)
    assert local.allowed_seconds == local.available_seconds == 30.0 - RESERVE_SECONDS
    assert local.allowed_seconds > (SyscallCeiling.INLINE.seconds or 0)


def test_a_call_with_too_little_of_its_step_left_is_refused() -> None:
    assert _budget(RESERVE_SECONDS + MIN_SECONDS - 0.5, SyscallCeiling.STEP).refused
    assert not _budget(RESERVE_SECONDS + MIN_SECONDS, SyscallCeiling.STEP).refused


def test_an_idle_only_deadline_leaves_the_class_ceiling_as_the_whole_bound() -> None:
    """Step-admission work (eager MCP activation) runs under one, and is not late."""

    inline = SyscallBudget.at(LocalDeadline.idle_only(), SyscallCeiling.INLINE, _NOW)
    assert inline.allowed_seconds == SyscallCeiling.INLINE.seconds
    assert not inline.refused

    unbounded = SyscallBudget.at(LocalDeadline.idle_only(), SyscallCeiling.STEP, _NOW)
    assert unbounded.allowed_seconds == float("inf")
    assert not unbounded.refused
    with pytest.raises(ValueError, match="needs a bounded budget"):
        _ = unbounded.allowed_ms


@given(
    remaining_seconds=st.floats(min_value=0.0, max_value=600.0),
    ceiling=st.sampled_from(tuple(SyscallCeiling)),
)
def test_no_syscall_ends_later_than_the_step_deadline_minus_the_reserve(
    remaining_seconds: float,
    ceiling: SyscallCeiling,
) -> None:
    budget = _budget(remaining_seconds, ceiling)
    assert budget.allowed_seconds <= budget.remaining_seconds - RESERVE_SECONDS
    cap = ceiling.seconds
    if cap is not None:
        assert budget.allowed_seconds <= cap
    assert budget.refused == (budget.allowed_seconds < MIN_SECONDS)


@given(
    remaining_seconds=st.floats(
        min_value=RESERVE_SECONDS + MIN_SECONDS, max_value=600.0
    )
)
def test_a_declared_class_carries_one_number_and_step_carries_what_it_allows(
    remaining_seconds: float,
) -> None:
    """The number the Agent is told is stable for a class, so a repeat matches."""

    declared = _budget(remaining_seconds, SyscallCeiling.SETTLE)
    if declared.allowed_seconds == SyscallCeiling.SETTLE.seconds:
        assert declared.stated_ceiling_seconds == 5
    step = _budget(remaining_seconds, SyscallCeiling.STEP)
    assert step.stated_ceiling_seconds <= step.allowed_seconds


# SFC-A-CEILING-DOES-NOT-COUNT-THE-RUNTIME-RECORD. A class ceiling bounds the
# provider's own work; a wait on a runtime Actor's reply is bounded by what the
# Step has available instead, and its time is added back to the ceiling.

_AVAILABLE_SECONDS = 30.0
_CEILING_SECONDS = 0.05
_RECORD_SECONDS = 0.2


def _guarded_budget() -> SyscallBudget:
    return SyscallBudget(
        ceiling=SyscallCeiling.INLINE,
        remaining_seconds=_AVAILABLE_SECONDS + RESERVE_SECONDS,
        available_seconds=_AVAILABLE_SECONDS,
        allowed_seconds=_CEILING_SECONDS,
    )


@pytest.mark.anyio
async def test_a_runtime_record_restores_only_the_provider_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = entered_at = _NOW
    monkeypatch.setattr(anyio, "current_time", lambda: now)
    # Inspect the real scope's deadline without activating a wall-clock timer.
    # The cancellation cases below exercise active scopes. A short timer here
    # can already have fired before the record starts on a loaded test worker.
    scope = anyio.CancelScope(deadline=entered_at + _CEILING_SECONDS)
    with syscall_ceiling(scope, _guarded_budget(), entered_at=entered_at):
        ceiling_deadline = scope.deadline
        now += 0.01
        record_started_at = now
        with outside_the_syscall_ceiling():
            assert scope.deadline == entered_at + _AVAILABLE_SECONDS
            now += _RECORD_SECONDS
            assert now > ceiling_deadline
        resumed_deadline = scope.deadline
    assert resumed_deadline == ceiling_deadline + (now - record_started_at)
    assert resumed_deadline - now == pytest.approx(
        _CEILING_SECONDS - (record_started_at - entered_at)
    )
    assert resumed_deadline <= entered_at + _AVAILABLE_SECONDS


@pytest.mark.anyio
async def test_a_persons_wait_bounds_nothing_and_is_given_back_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = entered_at = _NOW
    monkeypatch.setattr(anyio, "current_time", lambda: now)
    scope = anyio.CancelScope(deadline=entered_at + _CEILING_SECONDS)
    with syscall_ceiling(scope, _guarded_budget(), entered_at=entered_at):
        ceiling_deadline = scope.deadline
        with outside_the_syscall_ceiling_for_a_person():
            assert scope.deadline == math.inf
            now += 10 * _AVAILABLE_SECONDS
            with outside_the_syscall_ceiling():
                assert scope.deadline == math.inf
                now += _RECORD_SECONDS
        waited = now - entered_at
        assert scope.deadline == ceiling_deadline + waited


@pytest.mark.anyio
async def test_a_call_has_its_ceiling_whole_from_its_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = entered_at = _NOW
    monkeypatch.setattr(anyio, "current_time", lambda: now)
    scope = anyio.CancelScope(deadline=entered_at + _CEILING_SECONDS)
    with syscall_ceiling(scope, _guarded_budget(), entered_at=entered_at):
        now += 0.9 * _CEILING_SECONDS
        with starting_under_the_syscall_ceiling():
            assert scope.deadline == entered_at + _AVAILABLE_SECONDS
            now += _CEILING_SECONDS
        assert scope.deadline == now + _CEILING_SECONDS


@pytest.mark.anyio
async def test_a_refused_start_gives_no_time_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _NOW
    monkeypatch.setattr(anyio, "current_time", lambda: now)
    scope = anyio.CancelScope(deadline=now + _CEILING_SECONDS)
    with syscall_ceiling(scope, _guarded_budget(), entered_at=now):
        ceiling_deadline = scope.deadline
        with pytest.raises(LookupError), starting_under_the_syscall_ceiling():
            raise LookupError
        assert scope.deadline == ceiling_deadline


@pytest.mark.anyio
async def test_overlapping_records_are_taken_out_of_the_ceiling_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _NOW
    monkeypatch.setattr(anyio, "current_time", lambda: now)
    scope = anyio.CancelScope(deadline=now + _CEILING_SECONDS)
    with syscall_ceiling(scope, _guarded_budget(), entered_at=now):
        ceiling_deadline = scope.deadline
        with outside_the_syscall_ceiling():
            now += 0.1
            with outside_the_syscall_ceiling():
                now += 0.2
            now += 0.1
        assert scope.deadline == pytest.approx(ceiling_deadline + 0.4)


@pytest.mark.anyio
async def test_a_record_outliving_the_available_time_is_stopped() -> None:
    entered_at = anyio.current_time()
    budget = SyscallBudget(
        ceiling=SyscallCeiling.INLINE,
        remaining_seconds=RESERVE_SECONDS + _CEILING_SECONDS,
        available_seconds=_CEILING_SECONDS,
        allowed_seconds=_CEILING_SECONDS,
    )
    with (
        anyio.move_on_after(_CEILING_SECONDS) as scope,
        syscall_ceiling(scope, budget, entered_at=entered_at),
        outside_the_syscall_ceiling(),
    ):
        await anyio.sleep(_AVAILABLE_SECONDS)
    assert scope.cancelled_caught


@pytest.mark.anyio
async def test_own_work_after_a_record_is_still_stopped_at_the_ceiling() -> None:
    entered_at = anyio.current_time()
    with (
        anyio.move_on_after(_CEILING_SECONDS) as scope,
        syscall_ceiling(scope, _guarded_budget(), entered_at=entered_at),
    ):
        with outside_the_syscall_ceiling():
            await anyio.sleep(0)
        await anyio.sleep(_AVAILABLE_SECONDS)
    assert scope.cancelled_caught


@pytest.mark.anyio
async def test_a_record_after_the_call_ended_moves_nothing() -> None:
    entered_at = anyio.current_time()
    with (
        anyio.move_on_after(1.0) as scope,
        syscall_ceiling(scope, _guarded_budget(), entered_at=entered_at) as ceiling,
    ):
        pass
    deadline_at_exit = scope.deadline
    with ceiling.runtime_record():
        await anyio.sleep(0)
    assert scope.deadline == deadline_at_exit


@pytest.mark.anyio
async def test_a_record_outside_any_call_has_no_ceiling_to_leave() -> None:
    with anyio.CancelScope() as scope, outside_the_syscall_ceiling():
        await anyio.sleep(0)
    assert scope.deadline == float("inf")
