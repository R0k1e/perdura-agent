from __future__ import annotations

from perdura.infra.runtime.instance_lifecycle import new_change_setup_phase_command
from perdura.kernel.instance.setup import CHANGE_SETUP_PHASE_NAME, ChangeSetupPhase
from perdura.primitive.setup_phase import SetupPhase


def test_setup_phase_command_factory_allocates_complete_boundary_input() -> None:
    command = new_change_setup_phase_command(SetupPhase.INCOMPLETE)

    assert command.name == CHANGE_SETUP_PHASE_NAME
    assert isinstance(command.data, ChangeSetupPhase)
    assert command.data.phase is SetupPhase.INCOMPLETE
    assert command.data.caused_by is None
    assert command.data.occurred_at >= 0
    assert str(command.command_id).startswith("setup:")
    assert str(command.data.message_id).startswith(f"{command.command_id}:")
