"""Dashboard execution views identify each Context-owned Run directly."""

from __future__ import annotations

import pytest
from helpers.context_execution import bind_responsible
from helpers.dashboard_queries import StateReceipts, dashboard_queries
from helpers.upgraded_history import upgraded_state
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.driver_spec import LlmDriverSpec
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_result_queries import ContextResultQueries
from perdura.contracts.dashboard.inferences import DashboardInferencePhase
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import ErrorCategory
from perdura.kernel.run.failure import RunFailure
from perdura.kernel.run.models import RunInvocation, RunRecord
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    PrincipalId,
    RequestId,
    RunId,
)


def _call() -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId("read"),
        principal_id=PrincipalId("reader"),
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.DASHBOARD,
        trace_context=BoundaryTraceContext(),
    )


class _ReadPort(StateReceipts):
    def __init__(self, state: ContextState) -> None:
        self.state = state

    async def snapshot(self, call: BoundaryCallContext, context_id: ContextId):
        assert context_id == self.state.record.context_id
        return self.state

    async def applications(self, call, state, run_id=None):
        return ()

    async def pending_requests(self, call, state):
        return ()

    async def message(self, call, context_id, message_id):
        raise LookupError(message_id)

    async def resource(self, call, context_id, resource_id):
        raise LookupError(resource_id)


def _run(
    state: ContextState,
    run_id: str,
    *,
    phase: RunPhase,
    started_at: OccurredAt | None = None,
    settled_at: OccurredAt | None = None,
    failure: RunFailure | None = None,
) -> RunRecord:
    context_id = state.record.context_id
    return RunRecord(
        permission_goal_epoch=0,
        invocation=RunInvocation(
            context_id=context_id,
            run_id=RunId(run_id),
            operation_id=OperationId(f"invoke-{run_id}"),
        ),
        responsible_endpoint_id=state.record.responsible_endpoint_id,
        driver=LlmDriverSpec(description="Fixture execution"),
        configuration=resolve_context(ContextLineage(nodes=(state.record,))),
        admitted_message_id=MessageId(f"{run_id}-admitted"),
        admitted_at=OccurredAt(1),
        phase=phase,
        started_at=started_at,
        settled_at=settled_at,
        error=failure,
        system_recovery_ceiling=3,
    )


def _dashboard(runs: tuple[RunRecord, ...] = ()):
    context_id = ContextId("research")
    initial = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Research",
            instructions="Durable goal",
        ),
    )
    state = bind_responsible(initial)
    port = _ReadPort(upgraded_state(state.model_copy(update={"runs": runs})))
    return port, dashboard_queries(
        port,
        clock=lambda: OccurredAt(10),
        result_queries=ContextResultQueries(port, clock=lambda: OccurredAt(10)),
    )


@pytest.mark.anyio
async def test_context_without_runs_has_an_empty_run_list_not_a_pending_job():
    port, queries = _dashboard()

    view = await queries.inferences(_call(), port.state.record.context_id)

    assert view.context_id == port.state.record.context_id
    assert view.items == ()


@pytest.mark.anyio
async def test_run_list_keeps_each_execution_outcome_and_its_own_timeline():
    context_id = ContextId("research")
    base = ContextState(
        record=ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            title="Research",
            instructions="Durable goal",
        ),
    )
    state = bind_responsible(base)
    succeeded = _run(
        state,
        "succeeded",
        phase=RunPhase.SUCCEEDED,
        started_at=OccurredAt(2),
        settled_at=OccurredAt(5),
    )
    failed = _run(
        state,
        "failed",
        phase=RunPhase.FAILED,
        started_at=OccurredAt(6),
        settled_at=OccurredAt(7),
        failure=RunFailure(
            category=ErrorCategory.EXECUTION_FAILED,
            developer=DeveloperDiagnostic(summary="execution failed"),
            agent_sentence="execution failed",
            exit_code=7,
        ),
    )
    port, queries = _dashboard((succeeded, failed))

    view = await queries.inferences(_call(), context_id)

    assert tuple(item.inference_id for item in view.items) == (
        RunId("failed"),
        RunId("succeeded"),
    )
    by_id = {item.inference_id: item for item in view.items}
    assert (by_id[RunId("succeeded")].context_id, by_id[RunId("succeeded")].phase) == (
        context_id,
        DashboardInferencePhase.SUCCEEDED,
    )
    assert by_id[RunId("succeeded")].started_at == OccurredAt(2)
    assert by_id[RunId("succeeded")].settled_at == OccurredAt(5)
    assert by_id[RunId("failed")].phase is DashboardInferencePhase.FAILED
    assert by_id[RunId("failed")].started_at == OccurredAt(6)
    assert by_id[RunId("failed")].settled_at == OccurredAt(7)

    detail = await queries.inference(_call(), context_id, RunId("succeeded"))
    assert detail.inference.inference_id == RunId("succeeded")
    assert detail.inference.context_id == context_id


@pytest.mark.anyio
async def test_unknown_run_is_not_selected_from_another_run_in_the_same_context():
    port, queries = _dashboard(
        (
            _run(
                bind_responsible(
                    ContextState(
                        record=ContextRecord(
                            context_id=ContextId("research"),
                            parent_context_id=None,
                            layer=AgentRole.PERSONAL,
                            title="Research",
                            instructions="Durable goal",
                        ),
                    )
                ),
                "present",
                phase=RunPhase.RUNNING,
            ),
        )
    )

    with pytest.raises(LookupError, match="Inference does not exist"):
        await queries.inference(_call(), port.state.record.context_id, RunId("absent"))
