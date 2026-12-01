from __future__ import annotations

import pytest
from perdura.contracts.dashboard.setup import DashboardSetupStatusView
from perdura.primitive.setup_phase import SetupPhase
from pydantic import ValidationError


def test_setup_phase_has_one_kernel_authority() -> None:
    assert tuple(SetupPhase) == (
        SetupPhase.NOT_STARTED,
        SetupPhase.INCOMPLETE,
        SetupPhase.COMPLETE,
    )
    assert DashboardSetupStatusView.model_fields["phase"].annotation is SetupPhase
    assert set(DashboardSetupStatusView.model_fields) == {"phase"}


@pytest.mark.parametrize("phase", tuple(SetupPhase))
def test_dashboard_status_preserves_setup_phase_enum(phase: SetupPhase) -> None:
    view = DashboardSetupStatusView(phase=phase)

    assert view.phase is phase
    assert view.model_dump(mode="json") == {"phase": phase.value}


def test_dashboard_status_rejects_unknown_phase() -> None:
    with pytest.raises(ValidationError):
        DashboardSetupStatusView.model_validate({"phase": "broken"})


def test_dashboard_status_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        DashboardSetupStatusView.model_validate(
            {
                "phase": SetupPhase.NOT_STARTED,
                "derived_phase": SetupPhase.COMPLETE,
            }
        )
