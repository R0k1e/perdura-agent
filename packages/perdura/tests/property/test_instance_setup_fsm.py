from __future__ import annotations

import pytest
from helpers.instance_rows import InstanceDesk, instance_rows
from hypothesis import given
from hypothesis import strategies as st
from perdura.kernel.instance.setup import ChangeSetupPhase, InstanceSetupState
from perdura.primitive.identities import MessageId, OccurredAt
from perdura.primitive.setup_phase import SetupPhase
from transitions import MachineError

_LEGAL_TRANSITIONS = frozenset(
    {
        (SetupPhase.NOT_STARTED, SetupPhase.INCOMPLETE),
        (SetupPhase.NOT_STARTED, SetupPhase.COMPLETE),
        (SetupPhase.INCOMPLETE, SetupPhase.COMPLETE),
        (SetupPhase.COMPLETE, SetupPhase.INCOMPLETE),
    }
)
_PHASES = st.sampled_from(tuple(SetupPhase))


def test_setup_phase_is_the_exact_closed_three_state_domain() -> None:
    assert tuple(phase.value for phase in SetupPhase) == (
        "not_started",
        "incomplete",
        "complete",
    )


def _change(target: SetupPhase) -> ChangeSetupPhase:
    return ChangeSetupPhase(
        phase=target,
        message_id=MessageId(f"property-{target.value}"),
        occurred_at=OccurredAt(7.0),
        caused_by=None,
    )


@given(source=_PHASES, target=_PHASES)
def test_a_phase_changes_only_along_the_exact_transition_graph(
    source: SetupPhase,
    target: SetupPhase,
) -> None:
    desk = InstanceDesk(instance_rows(setup=InstanceSetupState(phase=source)))

    if (source, target) in _LEGAL_TRANSITIONS:
        desk.run(_change(target))
        assert desk.rows.setup == InstanceSetupState(phase=target)
        return

    with pytest.raises(MachineError):
        desk.run(_change(target))
    assert desk.rows.setup == InstanceSetupState(phase=source)
