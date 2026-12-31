from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import closing
from pathlib import Path

import pytest
from helpers.context_execution import responsible_descriptor
from helpers.context_store import open_context_store
from helpers.held_contexts import HeldContext
from helpers.lived_context import open_lived_context
from helpers.stored_context import StoredContext
from perdura.abi.observability import (
    AttentionGroupView,
    SpanRecord,
    StoreBytesView,
    TraceSummary,
    UsageSummaryView,
    UsageView,
)
from perdura.abi.plugin.provider import CostBasis, ProviderModelMetadata, UsageMetrics
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.abi.tool.availability import AgentRole
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.infra.diagnostics.observability_query import (
    InstanceReports,
    ObservabilityQueryProvider,
)
from perdura.infra.persistence.message_log.context_row_reads import ContextRowReader
from perdura.infra.telemetry.usage_file import OutsideCalls
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    InferenceTurnRecord,
)
from perdura.kernel.context.models import ContextDeclarations, ContextRecord
from perdura.kernel.context.reads import ContextRows, StandingAnswers
from perdura.kernel.context.rows import TURN
from perdura.kernel.execution.usage import ModelCall, ModelPrices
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
    OperationId,
    PrincipalId,
    RequestId,
)
from returns.result import Failure

CONTEXT_ID = ContextId("long-context")
RUN_ID = InferenceAddress("run-0")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source",
    (
        BoundarySourcePlane.PUBLIC,
        BoundarySourcePlane.BRIDGE,
        BoundarySourcePlane.INGRESS,
    ),
)
async def test_native_diagnostics_refuses_nonoperator_planes_before_read(
    source: BoundarySourcePlane,
) -> None:
    reads = _Reads()
    call = BoundaryCallContext(
        request_id=RequestId("diagnostics-plane"),
        principal_id=PrincipalId("operator"),
        capabilities=frozenset(),
        source_plane=source,
        trace_context=BoundaryTraceContext(),
    )
    result = await DiagnosticsQueries(ObservabilityQueryProvider(reads)).usage(
        call, CONTEXT_ID, RUN_ID
    )
    assert isinstance(result, Failure)


class _Reads:
    """Diagnostic ports over a stored Context, noting what is asked of them."""

    def __init__(self, held: StoredContext | None = None) -> None:
        self._held = held
        self.calls: list[tuple[str, object]] = []
        self.spans: tuple[SpanRecord, ...] = ()

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT:
        assert self._held is not None, "A refused or filtered read asks no Context"
        return await self._held.read(context_id, question)

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        measured = StoreBytesView(bytes=0, sampled_at="2026-10-23T00:00:00Z")
        return measured, measured, 1

    async def model_prices(self) -> ModelPrices:
        return ModelPrices()

    async def outside_calls(self) -> tuple[OutsideCalls, ...]:
        return ()

    async def usage(
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> UsageView:
        self.calls.append(("usage", (context_id, inference_id)))
        return UsageView(summary=UsageSummaryView())

    async def attention(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[AttentionGroupView, ...]:
        self.calls.append(("attention", (context_id, inference_id, limit)))
        return ()

    async def traces(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[TraceSummary, ...]:
        self.calls.append(("traces", (context_id, inference_id, limit)))
        return ()

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        self.calls.append(("trace_detail", trace_id))
        return self.spans

    async def diagnostics(
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        self.calls.append(("diagnostics", (context_id, inference_id)))
        return ()

    async def inference_diagnostics(
        self,
        *,
        context_id: ContextId,
        inference_ids: tuple[InferenceAddress, ...],
        native_inferences: tuple[ContextInferenceOrigin, ...] = (),
    ) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
        self.calls.append(("inference_diagnostics", (context_id, inference_ids)))
        return {}


@pytest.mark.asyncio
async def test_context_summary_exposes_run_comparison_without_telemetry(
    tmp_path: Path,
) -> None:
    """Context summary is a direct host read outside the plugin Bridge union."""
    held = await open_lived_context(tmp_path / "domain.db")
    try:
        provider = ObservabilityQueryProvider(_Reads(held))
        result = await provider.context_summary(held.store.context_id)
    finally:
        await held.close()

    payload = result.model_dump(mode="json")
    assert payload["inferences"] == []
    assert payload["operations"] == {
        "call_count": 0,
        "succeeded_count": 0,
        "failed_count": 0,
        "by_name": [],
    }


@pytest.mark.asyncio
async def test_native_filtered_reads_preserve_exact_owner() -> None:
    reads = _Reads()
    provider = ObservabilityQueryProvider(reads)
    await provider.usage(context_id=CONTEXT_ID, inference_id=RUN_ID)
    await provider.traces(context_id=CONTEXT_ID, inference_id=RUN_ID, limit=7)
    await provider.attention(context_id=CONTEXT_ID, inference_id=RUN_ID, limit=12)
    assert reads.calls == [
        ("usage", (CONTEXT_ID, RUN_ID)),
        ("traces", (CONTEXT_ID, RUN_ID, 7)),
        ("attention", (CONTEXT_ID, RUN_ID, 12)),
    ]


@pytest.mark.asyncio
async def test_instance_reports_streams_workspace_outside_and_total_tallies(
    tmp_path: Path,
) -> None:
    personal = ContextId("personal")
    workspace = ContextId("workspace")
    child = ContextId("child")
    missing = ContextId("missing")
    held: dict[ContextId, HeldContext] = {}
    for owner, parent, layer in (
        (personal, None, AgentRole.PERSONAL),
        (workspace, personal, AgentRole.WORKSPACE),
        (child, workspace, AgentRole.CHILD),
    ):
        context = HeldContext(
            ContextRecord(
                context_id=owner,
                parent_context_id=parent,
                layer=layer,
                instructions="work",
            )
        )
        if owner is not personal:
            tokens = 100 if owner == workspace else 250
            context.write(
                lambda tx, t=tokens, cid=owner: tx.put(
                    InferenceTurnRecord(
                        seq=0,
                        message_id=MessageId(f"msg-{cid}"),
                        inference_id=OperationId(f"inf-{cid}"),
                        turn=0,
                        model_id="m1",
                        completed_at=100.0,
                        finish_reason="stop",
                        usages=(UsageMetrics(input_tokens=t, output_tokens=10),),
                    )
                )
            )
        held[owner] = context

    directory = ContextDirectory(
        personal_context_id=personal,
        entries=tuple(
            ContextDirectoryEntry(
                intent=ContextProvisioningIntent(
                    context_id=owner,
                    parent_context_id=parent,
                    layer=layer,
                    operation_id=OperationId(f"op-{owner}"),
                    instructions="work",
                    initial_responsible=responsible_descriptor(owner),
                    initial_declarations=ContextDeclarations(),
                    parent_endpoint=None
                    if parent is None
                    else responsible_descriptor(parent),
                ),
                phase=ContextProvisioningPhase.READY,
                provisioning_message_id=MessageId(f"prov-{owner}"),
                opened_message_id=MessageId(f"open-{owner}"),
            )
            for owner, parent, layer in (
                (personal, None, AgentRole.PERSONAL),
                (workspace, personal, AgentRole.WORKSPACE),
                (child, workspace, AgentRole.CHILD),
                (missing, personal, AgentRole.WORKSPACE),
            )
        ),
    )

    class _InstanceReads(_Reads):
        input_price = 1000.0

        async def read[AnswerT](
            self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
        ) -> AnswerT:
            if context_id == missing:
                raise ContextRuntimeUnavailableError(context_id)
            return held[context_id].ask(question)

        async def model_prices(self) -> ModelPrices:
            return ModelPrices(
                {
                    "m1": ProviderModelMetadata(
                        model_name="m1",
                        provider="openai",
                        input_price_per_1m=self.input_price,
                        output_price_per_1m=2000.0,
                    )
                }
            )

        async def outside_calls(self) -> tuple[OutsideCalls, ...]:
            return (
                OutsideCalls(
                    at=200.0,
                    calls=(
                        ModelCall(
                            model_id="m1",
                            usage=UsageMetrics(input_tokens=50, output_tokens=5),
                        ),
                    ),
                ),
            )

    async def no_buckets() -> Mapping[tuple[ContextId, int], object]:
        return {}

    async def no_samples() -> tuple[()]:
        return ()

    reports = InstanceReports(
        reads=_InstanceReads(),
        directory=lambda: directory,
        buckets=no_buckets,
        samples=no_samples,
    )

    whole = await reports.instance_usage(context_id=None, since=None)
    assert whole.unavailable_context_ids == (missing,)
    assert whole.outside_contexts is not None
    assert whole.outside_contexts.model_call_count == 1
    assert whole.outside_contexts.input_tokens == 50
    assert whole.outside_contexts.total_cost == pytest.approx(0.06)
    rows = {row.context_id: row for row in whole.workspaces}
    assert set(rows) == {personal, workspace}
    assert rows[personal].context_count == 1
    assert rows[personal].usage.model_call_count == 0
    assert rows[workspace].context_count == 2
    assert rows[workspace].usage.input_tokens == 350
    assert rows[workspace].usage.output_tokens == 20
    assert rows[workspace].usage.cost_basis is CostBasis.ESTIMATED
    assert whole.total.model_call_count == 3
    assert whole.total.input_tokens == 400
    assert whole.total.output_tokens == 25
    assert whole.total.total_cost == pytest.approx(0.45)

    single = await reports.instance_usage(context_id=child, since=None)
    assert single.outside_contexts is None
    assert single.total.input_tokens == 250
    assert len(single.workspaces) == 1
    assert single.workspaces[0].context_id == workspace
    assert single.workspaces[0].context_count == 1

    # Read the same child from a store that keeps answers between questions.
    (turn,) = held[child].ask(lambda rows: rows.all(TURN))
    path = tmp_path / "child.db"
    store = await open_context_store(path, turn, context_id=child)
    try:
        with closing(ContextRowReader(path, child)) as reader:
            answers = StandingAnswers()
            reads: list[ContextId] = []

            class _RecurringReads(_InstanceReads):
                async def read[AnswerT](
                    self,
                    context_id: ContextId,
                    question: Callable[[ContextRows], AnswerT],
                ) -> AnswerT:
                    assert context_id == child
                    kept = answers.find(question)
                    if kept is not None:
                        return kept.answer
                    reads.append(context_id)
                    return reader.read(question, answers)

            source = _RecurringReads()
            recurring = InstanceReports(
                reads=source,
                directory=lambda: directory,
                buckets=no_buckets,
                samples=no_samples,
            )
            assert (
                await recurring.instance_usage(context_id=child, since=None) == single
            )
            source.input_price = 2000.0
            repriced = await recurring.instance_usage(context_id=child, since=None)
            assert repriced.total.input_tokens == 250
            assert repriced.total.total_cost == pytest.approx(0.52)
            assert reads == [child]

            added = turn.model_copy(
                update={"seq": 1, "message_id": MessageId("next"), "turn": 1}
            )
            await store.step(lambda tx: tx.put(added))
            answers = answers.after({TURN.name}, store.position)
            latest = await recurring.instance_usage(context_id=child, since=None)
            assert latest.total.model_call_count == 2
            assert latest.total.input_tokens == 500
            assert latest.total.total_cost == pytest.approx(1.04)
            assert reads == [child, child]
    finally:
        await store.log.close()
