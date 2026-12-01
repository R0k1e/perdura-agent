from __future__ import annotations

import pytest
from perdura.kernel.instance.setup import (
    CHANGE_SETUP_PHASE_NAME,
    SETUP_PHASE_CHANGED_NAME,
    ChangeSetupPhase,
    InstanceSetupState,
    SetupPhaseChanged,
    build_setup_phase_changed_message,
    decide_setup_phase_change,
    reduce_setup_phase_changed,
)
from perdura.primitive.identities import MessageId, OccurredAt
from perdura.primitive.setup_phase import SetupPhase
from transitions import MachineError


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


def test_change_setup_phase_decides_one_canonical_internal_message() -> None:
    state = InstanceSetupState(phase=SetupPhase.NOT_STARTED)
    change = _change(SetupPhase.INCOMPLETE)

    payload = decide_setup_phase_change(change, state)
    message = build_setup_phase_changed_message(change, payload)

    assert message.meta.id == MessageId("setup-incomplete")
    assert message.meta.name == SETUP_PHASE_CHANGED_NAME
    assert message.meta.at == OccurredAt(42.0)
    assert message.meta.reply_to is None
    assert message.meta.caused_by is None
    assert message.data == SetupPhaseChanged(phase=SetupPhase.INCOMPLETE)


def test_live_decision_and_replay_reduce_to_the_same_setup_state() -> None:
    initial = InstanceSetupState(phase=SetupPhase.COMPLETE)

    payload = decide_setup_phase_change(_change(SetupPhase.INCOMPLETE), initial)
    replayed = reduce_setup_phase_changed(initial, payload)

    assert replayed == InstanceSetupState(phase=SetupPhase.INCOMPLETE)


def test_decision_and_replay_both_reject_an_illegal_transition() -> None:
    state = InstanceSetupState(phase=SetupPhase.INCOMPLETE)
    change = _change(SetupPhase.NOT_STARTED)

    with pytest.raises(MachineError, match=r"incomplete.*not_started"):
        decide_setup_phase_change(change, state)

    with pytest.raises(MachineError, match=r"incomplete.*not_started"):
        reduce_setup_phase_changed(
            state,
            SetupPhaseChanged(phase=SetupPhase.NOT_STARTED),
        )
