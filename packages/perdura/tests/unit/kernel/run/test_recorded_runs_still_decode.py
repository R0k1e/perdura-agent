"""What a released build recorded of its Runs and Steps is still read as it was."""

from helpers.long_context_history import long_context
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.messages import RunChanged


def test_a_recorded_failure_without_an_origin_does_not_invent_one() -> None:
    error = RunFailure(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="Recorded failure"),
        agent_sentence="Recorded failure",
        exit_code=1,
    )
    (run,) = long_context(runs=1, steps_per_run=1, messages_per_run=0).state.runs
    recorded = run.model_copy(
        update={"phase": RunPhase.FAILED, "error": error}
    ).model_dump(mode="json")
    recorded.pop("failure_claim_origin", None)

    fact = RunChanged.model_validate({"run": recorded})

    assert fact.run.phase is RunPhase.FAILED
    assert fact.run.error == error
    assert fact.run.failure_claim_origin is None
