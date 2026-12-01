"""Instance setup state, transition decision, and state reduction."""

from __future__ import annotations

from typing import TypedDict

from perdura.abi.notice.message import (
    Message,
    MessageAuthority,
    MessageMeta,
    MessageSourceKind,
    RuntimeMessageSource,
)
from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.identities import (
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
    RuntimeComponentId,
)
from perdura.primitive.setup_phase import SetupPhase
from pydantic import BaseModel, ConfigDict
from transitions import Machine, MachineError

CHANGE_SETUP_PHASE_NAME = CommandName("instance.change_setup_phase")
SETUP_PHASE_CHANGED_NAME: MessageName = parse_message_name(
    "instance.setup_phase_changed"
)


class InstanceSetupState(BaseModel):
    """The setup slice rebuilt from the instance MessageLog."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: SetupPhase = SetupPhase.NOT_STARTED


class ChangeSetupPhase(BaseModel):
    """Complete deterministic input for one setup transition decision."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: SetupPhase
    expected_instance_position: LogPosition | None = None
    message_id: MessageId
    occurred_at: OccurredAt
    caused_by: MessageId | None


class SetupConfigurationChanged(RuntimeError):
    """The instance moved after the setup completion probe began."""


class SetupPhaseChanged(BaseModel):
    """The only durable setup-phase fact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: SetupPhase


class _SetupTransition(TypedDict):
    source: SetupPhase
    dest: SetupPhase


_SETUP_TRANSITIONS: tuple[_SetupTransition, ...] = (
    {
        "source": SetupPhase.NOT_STARTED,
        "dest": SetupPhase.INCOMPLETE,
    },
    {
        "source": SetupPhase.NOT_STARTED,
        "dest": SetupPhase.COMPLETE,
    },
    {
        "source": SetupPhase.INCOMPLETE,
        "dest": SetupPhase.COMPLETE,
    },
    {
        "source": SetupPhase.COMPLETE,
        "dest": SetupPhase.INCOMPLETE,
    },
)


def _build_setup_phase_machine() -> Machine:
    machine = Machine(
        model=None,
        states=[phase.value for phase in SetupPhase],
        initial=SetupPhase.NOT_STARTED.value,
        ignore_invalid_triggers=False,
        auto_transitions=False,
    )
    for transition in _SETUP_TRANSITIONS:
        machine.add_transition(
            "change",
            transition["source"].value,
            transition["dest"].value,
        )
    return machine


_SETUP_PHASE_MACHINE = _build_setup_phase_machine()


def _next_setup_phase(source: SetupPhase, target: SetupPhase) -> SetupPhase:
    valid_targets = frozenset(
        SetupPhase(transition.dest)
        for transition in _SETUP_PHASE_MACHINE.get_transitions(source=source.value)
    )
    if target not in valid_targets:
        raise MachineError(
            f"[instance_setup] invalid transition {source.value!r} -> {target.value!r}"
        )
    return target


def decide_setup_phase_change(
    change: ChangeSetupPhase,
    state: InstanceSetupState,
) -> SetupPhaseChanged:
    """Decide one legal setup transition against the setup state slice."""

    next_phase = _next_setup_phase(state.phase, change.phase)
    return SetupPhaseChanged(phase=next_phase)


def build_setup_phase_changed_message(
    change: ChangeSetupPhase,
    payload: SetupPhaseChanged,
) -> Message:
    """Build the deterministic canonical Message for one decided setup fact."""

    return Message(
        meta=MessageMeta(
            id=change.message_id,
            name=SETUP_PHASE_CHANGED_NAME,
            source=RuntimeMessageSource(
                kind=MessageSourceKind.RUNTIME,
                content_authority=MessageAuthority.RUNTIME,
                component_id=RuntimeComponentId("actor:backend"),
            ),
            at=change.occurred_at,
            caused_by=change.caused_by,
        ),
        data=payload,
    )


def reduce_setup_phase_changed(
    state: InstanceSetupState,
    payload: SetupPhaseChanged,
) -> InstanceSetupState:
    """Reduce one setup payload during deterministic Command processing."""

    next_phase = _next_setup_phase(state.phase, payload.phase)
    return InstanceSetupState(phase=next_phase)


__all__ = [
    "CHANGE_SETUP_PHASE_NAME",
    "SETUP_PHASE_CHANGED_NAME",
    "ChangeSetupPhase",
    "InstanceSetupState",
    "SetupConfigurationChanged",
    "SetupPhaseChanged",
    "build_setup_phase_changed_message",
    "decide_setup_phase_change",
    "reduce_setup_phase_changed",
]
