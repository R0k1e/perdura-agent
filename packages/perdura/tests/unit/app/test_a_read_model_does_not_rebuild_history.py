"""Native read models read the requested evidence rather than rebuild history.

The retired Job-wide JSON golden described a different public contract. These
checks protect native owner identity, prompt reconstruction and batched reads.
"""

from collections.abc import Callable
from pathlib import Path
from time import perf_counter

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import CONTEXT
from helpers.dashboard_queries import dashboard_queries
from helpers.histories_on_rows import (
    DashboardReads,
    DiagnosticReads,
    WorkedContext,
    open_worked_context,
)
from helpers.long_context_reads import call_context
from helpers.rows_read import record_rows_read
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.infra.persistence.message_log.stored_facts import StoredFacts
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticFileStore
from perdura.kernel.context.models import ContextDeclarations
from perdura.kernel.context.rows import CODE_RUN, CODE_RUN_RECORD, INFERENCE, TURN
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextDirectoryEntry,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    MessageId,
    OccurredAt,
    OperationId,
)

LONG_CONTEXT_ID = CONTEXT


async def _worked(
    path: Path,
    *,
    runs: int,
    steps: int,
    context_id: ContextId = CONTEXT,
    parent: ContextId | None = None,
    layer: AgentRole = AgentRole.PERSONAL,
) -> WorkedContext:
    context = await open_worked_context(
        path, context_id=context_id, parent=parent, layer=layer
    )
    for number in range(runs):
        inference = await context.answers(
            await context.hears(f"job-{number}"), inference_id=f"run-{number}"
        )
        for step in range(steps):
            await context.thinks_and_runs(
                f"{context_id}-code-{number}-{step}",
                inference,
                UsageMetrics(input_tokens=10, output_tokens=1),
                turn=step,
            )
        await context.concludes(inference, turn=steps)
    return context


@pytest.mark.parametrize("steps,runs", ((4, 2), (40, 6)))
async def test_context_summary_reads_one_diagnostic_batch(
    tmp_path: Path, steps: int, runs: int
) -> None:
    context = await _worked(tmp_path / "work.db", runs=runs, steps=steps)
    reads = DiagnosticReads(context.store)

    view = await ObservabilityQueryProvider(reads).context_summary(LONG_CONTEXT_ID)

    assert (len(reads.asked), reads.diagnostic_batches) == (1, 1)
    assert (view.context_id, view.inference_count, view.code_run_count) == (
        LONG_CONTEXT_ID,
        runs,
        runs * steps,
    )
    assert {item.inference_id for item in view.inferences} == {
        InferenceAddress(f"run-{index}") for index in range(runs)
    }
    await context.close()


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
async def test_dashboard_inference_list_uses_current_state_without_prompt_or_wake_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: int
) -> None:
    path = tmp_path / "work.db"
    context = await _worked(path, runs=4, steps=steps)
    reads = DashboardReads(context.store)
    queries = dashboard_queries(reads, clock=lambda: OccurredAt(100_000))
    read = record_rows_read(monkeypatch)
    messages_read: list[MessageId] = []
    facts = StoredFacts.messages

    def recorded_facts(self, message_ids):
        messages_read.extend(message_ids)
        return facts(self, message_ids)

    monkeypatch.setattr(StoredFacts, "messages", recorded_facts)

    view = await queries.inferences(call_context(), LONG_CONTEXT_ID)

    assert tuple(item.inference_id for item in view.items) == tuple(
        InferenceAddress(f"run-{index}") for index in reversed(range(4))
    )
    assert reads.asked == [LONG_CONTEXT_ID]
    assert messages_read == []
    # A list of Inferences reads one turn of each, however many it took.
    assert read.of(path, INFERENCE) == read.of(path, TURN) == 4
    assert read.of(path, CODE_RUN) == read.of(path, CODE_RUN_RECORD) == 0
    await context.close()


async def test_home_reads_thirty_aged_workspaces_from_the_directory(
    tmp_path: Path, record_property: Callable[[str, float], None]
) -> None:
    personal = ContextId("home-personal")
    owners = tuple(ContextId(f"aged-workspace-{index}") for index in range(30))
    stores = [(await open_worked_context(tmp_path / "p.db", context_id=personal)).store]
    for owner in owners:
        aged = await _worked(
            tmp_path / f"{owner}.db",
            runs=2,
            steps=4,
            context_id=owner,
            parent=personal,
            layer=AgentRole.WORKSPACE,
        )
        stores.append(aged.store)

    class Reads(DashboardReads):
        async def directory(self, call: object) -> ContextDirectory:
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

    def clock() -> OccurredAt:
        return OccurredAt(1_000_000)

    call = call_context()
    baseline = dashboard_queries(Reads(*stores), clock=clock)
    started = perf_counter()
    directory = await baseline.workspaces(call)
    await baseline.attention(call)
    for row in directory.items:
        await baseline.workspace_receipts(
            call, row.context_id, since=0, until=1_000_000, include_open=True
        )
    before = perf_counter() - started

    current = dashboard_queries(Reads(*stores), clock=clock)
    started = perf_counter()
    home = await current.workspaces(call, include_home=True)
    await current.attention(call)
    after = perf_counter() - started
    assert {row.context_id for row in home.home} == set(owners)
    assert all(row.totals.code_run_count > 0 for row in home.home)
    record_property("home_before_ms", round(before * 1000, 2))
    record_property("home_after_ms", round(after * 1000, 2))
    for store in stores:
        await store.log.close()
