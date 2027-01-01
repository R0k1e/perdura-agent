from __future__ import annotations

from helpers.instance_rows import instance_rows, run_command
from perdura.kernel.instance.setup import (
    CHANGE_SETUP_PHASE_NAME,
    SETUP_PHASE_CHANGED_NAME,
    ChangeSetupPhase,
    InstanceSetupState,
    SetupPhaseChanged,
)
from perdura.primitive.identities import MessageId, OccurredAt
from perdura.primitive.setup_phase import SetupPhase


def _change(phase: SetupPhase) -> ChangeSetupPhase:
    return ChangeSetupPhase(
        phase=phase,
        message_id=MessageId(f"setup-{phase.value}"),
        occurred_at=OccurredAt(42.0),
        caused_by=None,
    )


def test_fresh_instance_setup_state_starts_not_started() -> None:
    assert CHANGE_SETUP_PHASE_NAME == "instance.change_setup_phase"
    assert SETUP_PHASE_CHANGED_NAME == "instance.setup_phase_changed"
    assert InstanceSetupState().phase is SetupPhase.NOT_STARTED


def test_a_phase_change_states_one_fact() -> None:
    rows, (message,) = run_command(instance_rows(), _change(SetupPhase.INCOMPLETE))

    assert rows.setup == InstanceSetupState(phase=SetupPhase.INCOMPLETE)
    assert message.meta.id == MessageId("setup-incomplete")
    assert message.meta.name == SETUP_PHASE_CHANGED_NAME
    assert message.meta.at == OccurredAt(42.0)
    assert message.meta.reply_to is None
    assert message.meta.caused_by is None
    assert message.data == SetupPhaseChanged(phase=SetupPhase.INCOMPLETE)
