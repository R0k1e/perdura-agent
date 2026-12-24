"""Current Run boundary refusals always name the WorkItems holding them."""

from __future__ import annotations

import pytest
from perdura.kernel.context.work.records import WorkPhase
from perdura.kernel.run.boundary_refusal import (
    RunBoundaryHeldBy,
    RunBoundaryKind,
    RunBoundaryNextAction,
    RunBoundaryRefusal,
)
from perdura.primitive.identities import WorkItemId
from pydantic import ValidationError


@pytest.mark.parametrize("boundary", tuple(RunBoundaryKind))
def test_a_refusal_round_trips_its_complete_holder_set(
    boundary: RunBoundaryKind,
) -> None:
    held = RunBoundaryHeldBy(
        work_item_id=WorkItemId("held-item"),
        goal="Wait for the prerequisite",
        phase=WorkPhase.ACTIVE,
        next_action=RunBoundaryNextAction.NEVER_STARTED,
    )
    refusal = RunBoundaryRefusal(
        boundary=boundary, held_by=(held,), compliant_open_items=2
    )
    assert RunBoundaryRefusal.model_validate_json(refusal.model_dump_json()) == refusal
    with pytest.raises(ValidationError):
        RunBoundaryRefusal(boundary=boundary, held_by=(), compliant_open_items=0)
