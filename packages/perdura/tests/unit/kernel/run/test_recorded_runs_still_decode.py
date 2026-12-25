"""What a released build recorded of its Runs and Steps is still read as it was."""

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import DriverKind, LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.tool.availability import AgentRole
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.execution.models import AttemptOrdinal, ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.messages import RunChanged
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    EndpointId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
)


def _running_run() -> RunRecord:
    context = ContextRecord(
        context_id=ContextId("context-1"),
        parent_context_id=None,
        layer=AgentRole.PERSONAL,
        instructions="Write the report",
    )
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=context.context_id,
            run_id=RunId("run-1"),
            operation_id=OperationId("run-1:admission"),
        ),
        responsible_endpoint_id=EndpointId("context:context-1"),
        driver=LlmDriverSpec(kind=DriverKind.LLM, model_id="model", description="Work"),
        configuration=resolve_context(ContextLineage(nodes=(context,))),
        phase=RunPhase.RUNNING,
        attempt=AttemptOrdinal(1),
        admitted_message_id=MessageId("run-1:admitted"),
        admitted_at=OccurredAt(1),
        transition_message_id=MessageId("run-1:transitioned"),
        transitioned_at=OccurredAt(2),
        started_at=OccurredAt(2),
        system_recovery_ceiling=3,
    )


def test_a_recorded_failure_without_an_origin_does_not_invent_one() -> None:
    error = RunFailure(
        category=ErrorCategory.EXECUTION_FAILED,
        developer=DeveloperDiagnostic(summary="Recorded failure"),
        agent_sentence="Recorded failure",
        exit_code=1,
    )
    recorded = (
        _running_run()
        .model_copy(update={"phase": RunPhase.FAILED, "error": error})
        .model_dump(mode="json")
    )
    recorded.pop("failure_claim_origin", None)

    fact = RunChanged.model_validate({"run": recorded})

    assert fact.run.phase is RunPhase.FAILED
    assert fact.run.error == error
    assert fact.run.failure_claim_origin is None
