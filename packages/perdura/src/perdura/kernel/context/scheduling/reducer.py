"""Pure decisions and state reducers for Job-owned schedules."""

from __future__ import annotations

from typing import TypedDict

from perdura.kernel.context.scheduling.models import (
    CancelSchedule,
    FireSchedule,
    RegisterSchedule,
    ScheduleCancelled,
    ScheduleFired,
    SchedulePhase,
    ScheduleRecord,
    ScheduleRegistered,
    ScheduleState,
)
from perdura.kernel.messaging.command_refusal import CommandRefusal
from transitions import Machine, MachineError


class ScheduleTransitionError(CommandRefusal, ValueError):
    """A schedule Command or Message violates the durable schedule contract."""


class _ScheduleTransition(TypedDict):
    trigger: str
    source: SchedulePhase
    dest: SchedulePhase


_SCHEDULE_TRANSITIONS: tuple[_ScheduleTransition, ...] = (
    {
        "trigger": "fire",
        "source": SchedulePhase.PENDING,
        "dest": SchedulePhase.FIRED,
    },
    {
        "trigger": "cancel",
        "source": SchedulePhase.PENDING,
        "dest": SchedulePhase.CANCELLED,
    },
)


def _build_schedule_machine() -> Machine:
    machine = Machine(
        model=None,
        states=[phase.value for phase in SchedulePhase],
        initial=SchedulePhase.PENDING.value,
        ignore_invalid_triggers=False,
        auto_transitions=False,
    )
    for transition in _SCHEDULE_TRANSITIONS:
        machine.add_transition(
            transition["trigger"],
            transition["source"].value,
            transition["dest"].value,
        )
    return machine


_SCHEDULE_MACHINE = _build_schedule_machine()


def _next_phase(
    phase: SchedulePhase,
    *,
    trigger: str,
) -> SchedulePhase:
    transitions = _SCHEDULE_MACHINE.get_transitions(
        trigger=trigger,
        source=phase.value,
    )
    if len(transitions) != 1:
        raise MachineError(
            f"schedule transition is illegal; phase={phase.value!r} trigger={trigger!r}"
        )
    return SchedulePhase(transitions[0].dest)


def decide_register_schedule(
    command: RegisterSchedule,
    state: ScheduleState,
) -> ScheduleRegistered:
    if state.get(command.schedule_id) is not None:
        raise ScheduleTransitionError(
            "decide_register_schedule: schedule already exists; "
            f"schedule_id={command.schedule_id!r}"
        )
    return ScheduleRegistered.model_validate(command.model_dump(mode="python"))


def decide_fire_schedule(
    command: FireSchedule,
    state: ScheduleState,
) -> ScheduleFired:
    record = state.require(command.schedule_id)
    _next_phase(record.phase, trigger="fire")
    if command.fired_at < record.due_at:
        raise ScheduleTransitionError(
            "decide_fire_schedule: schedule is not due; "
            f"schedule_id={command.schedule_id!r} due_at={record.due_at!r} "
            f"fired_at={command.fired_at!r}"
        )
    return ScheduleFired(
        schedule_id=command.schedule_id,
        fired_at=command.fired_at,
    )


def decide_cancel_schedule(
    command: CancelSchedule,
    state: ScheduleState,
) -> ScheduleCancelled:
    record = state.require(command.schedule_id)
    _next_phase(record.phase, trigger="cancel")
    return ScheduleCancelled(
        schedule_id=command.schedule_id,
        reason=command.reason,
    )


def reduce_schedule_registered(
    state: ScheduleState,
    payload: ScheduleRegistered,
) -> ScheduleState:
    if state.get(payload.schedule_id) is not None:
        raise ScheduleTransitionError(
            "reduce_schedule_registered: schedule already exists; "
            f"schedule_id={payload.schedule_id!r}"
        )
    record = ScheduleRecord(
        schedule_id=payload.schedule_id,
        purpose=payload.purpose,
        due_at=payload.due_at,
        target=payload.target,
    )
    return ScheduleState(schedules=(*state.schedules, record))


def reduce_schedule_fired(
    state: ScheduleState,
    payload: ScheduleFired,
) -> ScheduleState:
    record = state.require(payload.schedule_id)
    phase = _next_phase(record.phase, trigger="fire")
    if payload.fired_at < record.due_at:
        raise ScheduleTransitionError(
            "reduce_schedule_fired: schedule is not due; "
            f"schedule_id={payload.schedule_id!r} due_at={record.due_at!r} "
            f"fired_at={payload.fired_at!r}"
        )
    replacement = record.model_copy(
        update={
            "phase": phase,
            "fired_at": payload.fired_at,
        }
    )
    return _replace_record(state, replacement)


def reduce_schedule_cancelled(
    state: ScheduleState,
    payload: ScheduleCancelled,
) -> ScheduleState:
    record = state.require(payload.schedule_id)
    phase = _next_phase(record.phase, trigger="cancel")
    replacement = record.model_copy(
        update={
            "phase": phase,
            "cancel_reason": payload.reason,
        }
    )
    return _replace_record(state, replacement)


def _replace_record(
    state: ScheduleState,
    replacement: ScheduleRecord,
) -> ScheduleState:
    return ScheduleState(
        schedules=tuple(
            replacement if record.schedule_id == replacement.schedule_id else record
            for record in state.schedules
        )
    )


__all__ = [
    "ScheduleTransitionError",
    "decide_cancel_schedule",
    "decide_fire_schedule",
    "decide_register_schedule",
    "reduce_schedule_cancelled",
    "reduce_schedule_fired",
    "reduce_schedule_registered",
]
