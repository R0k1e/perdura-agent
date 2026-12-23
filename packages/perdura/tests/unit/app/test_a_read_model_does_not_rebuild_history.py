"""Native read models read the requested evidence rather than rebuild history.

The retired Job-wide JSON golden described a different public contract. These
checks protect native owner identity, prompt reconstruction and batched reads.
"""

from collections.abc import Callable
from pathlib import Path
from time import perf_counter

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.long_context_history import LONG_CONTEXT_ID, long_context
from helpers.long_context_reads import (
    LongContextObservabilityReads,
    LongContextStepReads,
    call_context,
)
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.notice.message_name import MessageName
from perdura.abi.plugin.endpoint import dashboard_endpoint_id
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import BoundaryCallContext
from perdura.app.context_activity_queries import ContextActivityQueries
from perdura.app.context_dashboard_queries import ContextDashboardQueries
from perdura.app.context_result_queries import ContextResultQueries
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticFileStore
from perdura.kernel.communication.attention_queries import (
    attention_by_reader,
    attention_summary,
)
from perdura.kernel.communication.models import PostedCommunicationMessage
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.state import ContextState
from perdura.kernel.context.work.records import WorkPhase, WorkState
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.message_log import PositionedMessage
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
)


@pytest.mark.parametrize("steps,runs", ((4, 2), (40, 6)))
async def test_context_summary_reads_one_diagnostic_batch(
    steps: int, runs: int
) -> None:
    fixture = long_context(
        runs=runs,
        steps_per_run=steps,
        messages_per_run=12,
    )
    reads = LongContextObservabilityReads(fixture)
    view = await ObservabilityQueryProvider(reads).context_summary(LONG_CONTEXT_ID)
    assert (reads.snapshots, reads.diagnostic_reads) == (1, 1)
    assert (view.context_id, view.inference_count, view.code_run_count) == (
        LONG_CONTEXT_ID,
        runs,
        runs * steps,
    )
    assert {item.inference_id for item in view.inferences} == {
        run.invocation.run_id for run in fixture.state.runs
    }


def test_shared_context_attention_batch_matches_individual_readers() -> None:
    state = long_context(runs=5, steps_per_run=2, messages_per_run=40).state
    readers = (
        dashboard_endpoint_id(LONG_CONTEXT_ID),
        state.record.responsible_endpoint_id,
    )
    assert readers[1] is not None
    settled = frozenset(
        (LONG_CONTEXT_ID, run.invocation.run_id)
        for run in state.runs
        if run.phase in (RunPhase.SUCCEEDED, RunPhase.FAILED, RunPhase.CANCELLED)
    )
    together = attention_by_reader(
        state.communication, readers, unanswerable_runs=settled
    )
    assert together == {
        reader: attention_summary(
            state.communication, reader, unanswerable_runs=settled
        )
        for reader in readers
    }


def test_one_diagnostic_batch_matches_exact_context_run_reads(tmp_path: Path) -> None:
    store = RuntimeDiagnosticFileStore(
        tmp_path / "diagnostics.jsonl", retention_max_records=1000
    )
    runs = tuple(InferenceAddress(f"run-{index}") for index in range(3))
    try:
        for owner in (LONG_CONTEXT_ID, ContextId("other-context")):
            for ordinal in range(12):
                store.publish(
                    RuntimeDiagnosticDraft(
                        severity=RuntimeDiagnosticSeverity.WARNING
                        if ordinal % 2
                        else RuntimeDiagnosticSeverity.ERROR,
                        code=RuntimeDiagnosticCode.SANDBOX_RESTART,
                        occurred_at=float(ordinal),
                        summary=f"diagnostic {ordinal}",
                        context_id=owner,
                        inference_id=runs[ordinal % 3],
                    )
                )
        together = store.list_inference_records(
            LONG_CONTEXT_ID, (*runs, InferenceAddress("silent-run")), limit=3
        )
        assert together == {
            run_id: store.list_records(
                context_id=LONG_CONTEXT_ID, inference_id=run_id, limit=3
            )
            for run_id in runs
        }
        assert all(
            record.context_id == LONG_CONTEXT_ID
            for records in together.values()
            for record in records
        )
    finally:
        store.close()


@pytest.mark.parametrize("steps", (12, 40))
async def test_dashboard_run_list_uses_current_state_without_prompt_or_wake_reads(
    steps: int,
) -> None:
    fixture = long_context(
        runs=4,
        steps_per_run=steps,
        messages_per_run=13,
    )
    reads = LongContextStepReads(fixture)
    queries = ContextDashboardQueries(
        reads,
        clock=lambda: OccurredAt(1000),
        result_queries=ContextResultQueries(reads, clock=lambda: OccurredAt(1000)),
    )
    view = await queries.inferences(call_context(), LONG_CONTEXT_ID)
    assert tuple(item.inference_id for item in view.items) == tuple(
        run.invocation.run_id for run in reversed(fixture.state.runs)
    )
    assert reads.snapshots == 1
    assert (reads.message_reads, reads.batches) == ([], [])


async def test_home_reads_thirty_aged_workspaces_from_the_directory(
    record_property: Callable[[str, float], None],
) -> None:
    fixture = long_context(runs=6, steps_per_run=40, messages_per_run=40)
    personal = ContextId("home-personal")
    owners = tuple(ContextId(f"aged-workspace-{index}") for index in range(30))
    snapshots = {
        owner: fixture.state.model_copy(
            update={
                "record": fixture.state.record.model_copy(
                    update={
                        "context_id": owner,
                        "parent_context_id": personal,
                        "layer": AgentRole.WORKSPACE,
                    }
                ),
                "work": WorkState(
                    items=tuple(
                        item.model_copy(
                            update={"context_id": owner, "phase": WorkPhase.COMPLETED}
                        )
                        for item in fixture.state.work.items
                    ),
                ),
            }
        )
        for owner in owners
    }

    snapshots[personal] = ContextState(
        record=ContextRecord(
            context_id=personal,
            parent_context_id=None,
            layer=AgentRole.PERSONAL,
            instructions="Personal",
        )
    )

    class AgedDirectoryReads(LongContextStepReads):
        async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
            return ContextDirectory(
                personal_context_id=personal,
                entries=tuple(
                    ContextDirectoryEntry(
                        intent=ContextProvisioningIntent(
                            context_id=owner,
                            parent_context_id=None if owner == personal else personal,
                            layer=AgentRole.PERSONAL
                            if owner == personal
                            else AgentRole.WORKSPACE,
                            operation_id=OperationId(str(owner)),
                            instructions="Review the recorded history",
                            initial_responsible=responsible_descriptor(owner),
                            initial_declarations=ContextDeclarations(),
                            parent_endpoint=None
                            if owner == personal
                            else responsible_descriptor(personal),
                        ),
                        phase=ContextProvisioningPhase.READY,
                        provisioning_message_id=MessageId(f"provision-{owner}"),
                        opened_message_id=MessageId(f"open-{owner}"),
                    )
                    for owner in (personal, *owners)
                ),
            )

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(
            self, call: BoundaryCallContext, context_id: ContextId
        ) -> ContextState:
            return snapshots[context_id]

        async def pending_requests(
            self, call: BoundaryCallContext, state: ContextState
        ) -> tuple[PostedCommunicationMessage, ...]:
            return ()

    class AgedActivityReads:
        async def directory(self, call: BoundaryCallContext) -> ContextDirectory:
            return await AgedDirectoryReads(fixture).directory(call)

        async def current(self, call, context_id):
            return (await self.snapshot(call, context_id)).current_view()

        async def snapshot(
            self, call: BoundaryCallContext, context_id: ContextId
        ) -> ContextState:
            return snapshots[context_id]

        async def message(
            self,
            call: BoundaryCallContext,
            context_id: ContextId,
            message_id: MessageId,
        ) -> PositionedMessage | None:
            return None

        async def named_time_page(
            self,
            call: BoundaryCallContext,
            context_id: ContextId,
            *,
            name: MessageName,
            high_water: LogPosition,
            before: tuple[OccurredAt, LogPosition] | None,
            not_before: OccurredAt | None,
            limit: int,
        ) -> tuple[PositionedMessage, ...]:
            return ()

    def query() -> ContextDashboardQueries:
        reads = AgedDirectoryReads(fixture)

        def clock() -> OccurredAt:
            return OccurredAt(1_000_000)

        return ContextDashboardQueries(
            reads,
            clock=clock,
            result_queries=ContextResultQueries(reads, clock=clock),
            activity_queries=ContextActivityQueries(AgedActivityReads()),
        )

    call = call_context()
    baseline = query()
    started = perf_counter()
    directory = await baseline.workspaces(call)
    await baseline.attention(call)
    for row in directory.items:
        await baseline.workspace_receipts(
            call, row.context_id, since=900_000, until=1_000_000, include_open=True
        )
    before = perf_counter() - started

    current = query()
    started = perf_counter()
    home = await current.workspaces(call, include_home=True)
    await current.attention(call)
    after = perf_counter() - started
    assert {row.context_id for row in home.home if row.working} == set(owners)
    assert all(row.totals.code_run_count > 0 for row in home.home)
    record_property("home_before_ms", round(before * 1000, 2))
    record_property("home_after_ms", round(after * 1000, 2))
