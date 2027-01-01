"""Instance setup state, transition decision, and state reduction."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.kernel.instance.rows import InstanceTransaction

from typing import TypedDict

from perdura.abi.notice.message_name import MessageName, parse_message_name
from perdura.primitive.identities import (
    CommandName,
    LogPosition,
    MessageId,
    OccurredAt,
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


def change_setup_phase(tx: InstanceTransaction, data: ChangeSetupPhase) -> None:
    if (
        data.expected_instance_position is not None
        and data.expected_instance_position != tx.rows.log_position
    ):
        raise SetupConfigurationChanged(
            "setup completion expected instance position "
            f"{data.expected_instance_position}, found {tx.rows.log_position}"
        )
    phase = _next_setup_phase(tx.rows.setup.phase, data.phase)
    tx.put(InstanceSetupState(phase=phase))
    tx.fact(
        SETUP_PHASE_CHANGED_NAME,
        SetupPhaseChanged(phase=phase),
        caused_by=data.caused_by,
    )


__all__ = [
    "CHANGE_SETUP_PHASE_NAME",
    "SETUP_PHASE_CHANGED_NAME",
    "ChangeSetupPhase",
    "InstanceSetupState",
    "SetupConfigurationChanged",
    "SetupPhaseChanged",
    "change_setup_phase",
]
