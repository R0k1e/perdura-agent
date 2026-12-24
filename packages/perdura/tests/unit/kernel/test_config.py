"""ExecutionConfig's declared decision-phase timeout and cancellation
escalation bound.

CANCELLED-STEP-011: raising either the decision-phase or the compute-phase
(`runtime_operation_timeout_seconds`) execution ceiling cannot start
hard-cancelling work that is merely slow.

decision_phase_timeout_seconds is its own sibling budget: the decision phase
and the compute phase run sequentially, so the escalation bound is their sum.
"""

from __future__ import annotations

from perdura.kernel.config import ExecutionConfig


def test_unstated_decision_phase_timeout_resolves_to_the_compute_ceiling() -> None:
    config = ExecutionConfig(runtime_operation_timeout_seconds=300.0)

    assert config.decision_phase_timeout_seconds == 300.0


def test_stated_decision_phase_timeout_is_independent_of_the_compute_ceiling() -> None:
    config = ExecutionConfig(
        runtime_operation_timeout_seconds=300.0,
        decision_phase_timeout_seconds=900.0,
    )

    assert config.decision_phase_timeout_seconds == 900.0
    assert config.runtime_operation_timeout_seconds == 300.0


def test_cancellation_escalation_sums_every_phase_budget() -> None:
    config = ExecutionConfig(runtime_operation_timeout_seconds=300.0)

    assert config.settlement_timeout_seconds == 5.0
    assert config.decision_phase_timeout_seconds == 300.0
    assert config.cancellation_escalation_seconds == 610.0


def test_stated_decision_timeout_with_a_shorter_compute_ceiling() -> None:
    config = ExecutionConfig(
        runtime_operation_timeout_seconds=30.0,
        decision_phase_timeout_seconds=300.0,
    )

    assert config.runtime_operation_timeout_seconds == 30.0
    assert config.decision_phase_timeout_seconds == 300.0
    assert config.cancellation_escalation_seconds == 340.0


def test_escalation_sums_a_stated_decision_phase_timeout_too() -> None:
    config = ExecutionConfig(
        runtime_operation_timeout_seconds=300.0,
        decision_phase_timeout_seconds=100.0,
    )

    # 100.0 (decision) + 300.0 (compute) + 5.0 (grace) + 5.0 (settlement), not
    # 300.0 + 300.0 + 5.0 + 5.0 -- the bound reads the caller's own decision-phase
    # timeout rather than assuming it equals the compute one.
    assert config.cancellation_escalation_seconds == 410.0
