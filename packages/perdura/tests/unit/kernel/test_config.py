"""StepExecutionConfig's declared decision-phase timeout and cancellation
escalation bound.

CANCELLED-STEP-011: cancellation_escalation_seconds moved from a derived
constructor argument onto this config, with a validator that preserves the
property the derivation used to protect -- raising either the decision-phase
or the compute-phase (`runtime_operation_timeout_seconds`) execution ceiling
cannot start hard-cancelling Steps that are merely slow.

decision_phase_timeout_seconds is its own sibling budget, independent of
runtime_operation_timeout_seconds: a Step's decision phase (the model
completion) and compute phase (the sandboxed execution) run sequentially, so
their worst-case total -- and therefore cancellation_escalation_seconds'
minimum -- is their sum, not either one alone.
"""

from __future__ import annotations

import pytest
from perdura.kernel.config import StepExecutionConfig
from pydantic import ValidationError


def test_unstated_decision_phase_timeout_resolves_to_the_compute_ceiling() -> None:
    config = StepExecutionConfig(runtime_operation_timeout_seconds=300.0)

    assert config.decision_phase_timeout_seconds == 300.0


def test_stated_decision_phase_timeout_is_independent_of_the_compute_ceiling() -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=300.0,
        decision_phase_timeout_seconds=900.0,
    )

    assert config.decision_phase_timeout_seconds == 900.0
    assert config.runtime_operation_timeout_seconds == 300.0


def test_shipped_defaults_resolve_cancellation_escalation_to_610_seconds() -> None:
    config = StepExecutionConfig(runtime_operation_timeout_seconds=300.0)

    assert config.step_settlement_timeout_seconds == 5.0
    assert config.decision_phase_timeout_seconds == 300.0
    assert config.compute_stop_grace_seconds == 5.0
    assert config.cancellation_escalation_seconds == 610.0


def test_stated_decision_timeout_with_a_shorter_compute_ceiling() -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=30.0,
        decision_phase_timeout_seconds=300.0,
    )

    assert config.runtime_operation_timeout_seconds == 30.0
    assert config.decision_phase_timeout_seconds == 300.0
    assert config.cancellation_escalation_seconds == 340.0


def test_unstated_escalation_sums_a_stated_decision_phase_timeout_too() -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=300.0,
        decision_phase_timeout_seconds=100.0,
    )

    # 100.0 (decision) + 300.0 (compute) + 5.0 (grace) + 5.0 (settlement), not
    # 300.0 + 300.0 + 5.0 + 5.0 -- the unstated-escalation resolver reads the caller's own
    # decision-phase timeout rather than assuming it equals the compute one.
    assert config.cancellation_escalation_seconds == 410.0


def test_cancellation_escalation_seconds_equal_to_the_bound_is_accepted() -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=300.0,
        decision_phase_timeout_seconds=300.0,
        step_settlement_timeout_seconds=5.0,
        compute_stop_grace_seconds=5.0,
        cancellation_escalation_seconds=610.0,
    )

    assert config.cancellation_escalation_seconds == 610.0


def test_cancellation_escalation_seconds_above_the_bound_is_accepted() -> None:
    config = StepExecutionConfig(
        runtime_operation_timeout_seconds=300.0,
        decision_phase_timeout_seconds=300.0,
        step_settlement_timeout_seconds=5.0,
        cancellation_escalation_seconds=900.0,
    )

    assert config.cancellation_escalation_seconds == 900.0


def test_cancellation_escalation_seconds_below_the_bound_is_refused() -> None:
    with pytest.raises(ValidationError, match="cancellation_escalation_seconds"):
        StepExecutionConfig(
            runtime_operation_timeout_seconds=300.0,
            decision_phase_timeout_seconds=300.0,
            step_settlement_timeout_seconds=5.0,
            cancellation_escalation_seconds=609.9,
        )
