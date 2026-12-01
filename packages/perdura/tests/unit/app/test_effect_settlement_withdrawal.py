"""Both restart paths record a started operation as outcome-unknown.

The off switch withdraws the Agent-visible uncertainty surface. It does not
select a second settlement command.
"""

from __future__ import annotations

import pytest
from perdura.app.ablation_surfaces import (
    EFFECT_SETTLEMENT_SURFACE,
    projects_recorded_effect_uncertainty,
    resolved_interrupted_operation_recovery,
    resolved_lost_outcome_settlement,
    withdrawn_tool_modules,
)
from perdura.app.syscall_reconciliation import settle_lost_outcome_as_unknown
from perdura.kernel.ablation import AblationLevel, AblationPolicy, ResearchSubAblation
from perdura.kernel.run.interrupted_step_recovery import settle_interrupted_operation


def _withdrawn() -> AblationPolicy:
    return AblationPolicy(
        research=ResearchSubAblation(
            effect_settlement=False,
            reason="measure whether carrying an unknown effect status matters",
        )
    )


@pytest.mark.parametrize(
    "policy",
    (
        AblationPolicy(),
        AblationPolicy(level=AblationLevel.MINUS_N),
        AblationPolicy(
            research=ResearchSubAblation(
                guide=False,
                reason="a withdrawal of something else entirely",
            )
        ),
    ),
)
def test_every_run_that_holds_effect_settlement_settles_on_both_paths(
    policy: AblationPolicy,
) -> None:
    assert resolved_interrupted_operation_recovery(policy) is (
        settle_interrupted_operation
    )
    assert resolved_lost_outcome_settlement(policy) is settle_lost_outcome_as_unknown


def test_a_withdrawn_settlement_keeps_one_settler_and_withdraws_its_surface() -> None:
    policy = _withdrawn()

    assert resolved_interrupted_operation_recovery(policy) is (
        settle_interrupted_operation
    )
    assert resolved_lost_outcome_settlement(policy) is settle_lost_outcome_as_unknown
    assert projects_recorded_effect_uncertainty(policy) is False
    assert EFFECT_SETTLEMENT_SURFACE in withdrawn_tool_modules(
        policy, chromium_ready=True
    )
    assert EFFECT_SETTLEMENT_SURFACE not in withdrawn_tool_modules(
        AblationPolicy(), chromium_ready=True
    )
