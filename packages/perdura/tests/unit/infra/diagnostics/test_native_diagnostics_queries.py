from __future__ import annotations

from collections.abc import Mapping

import pytest
from helpers.long_context_history import long_context
from helpers.long_context_reads import LongContextObservabilityReads
from perdura.abi.observability import (
    AttentionGroupView,
    SpanRecord,
    TraceSummary,
    UsageSummaryView,
    UsageView,
)
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ContextId,
    PrincipalId,
    RequestId,
    RunId,
)
from returns.result import Failure

CONTEXT_ID = ContextId("long-context")
RUN_ID = RunId("run-0")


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


class _Reads(LongContextObservabilityReads):
    def __init__(self, *, with_run: bool = False) -> None:
        super().__init__(long_context(runs=1, steps_per_run=2, messages_per_run=0))
        self.calls: list[tuple[str, object]] = []
        base = self.fixture.state
        self.spans: tuple[SpanRecord, ...] = ()
        self.state = (
            base
            if with_run
            else ContextState(
                record=base.record,
                communication=base.communication,
            )
        )

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        self.calls.append(("snapshot", context_id))
        if context_id != self.state.record.context_id:
            raise LookupError("Unknown Context")
        return self.state

    async def usage(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> UsageView:
        self.calls.append(("usage", (context_id, run_id)))
        return UsageView(summary=UsageSummaryView())

    async def attention(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[AttentionGroupView, ...]:
        self.calls.append(("attention", (context_id, run_id, limit)))
        return ()

    async def traces(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[TraceSummary, ...]:
        self.calls.append(("traces", (context_id, run_id, limit)))
        return ()

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        self.calls.append(("trace_detail", trace_id))
        return self.spans

    async def run_spans(
        self, *, context_id: ContextId, run_id: RunId
    ) -> tuple[SpanRecord, ...]:
        self.calls.append(("run_spans", (context_id, run_id)))
        return ()

    async def diagnostics(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> tuple[RuntimeDiagnosticRecord, ...]:
        self.calls.append(("diagnostics", (context_id, run_id)))
        return ()

    async def run_diagnostics(
        self, *, context_id: ContextId, run_ids: tuple[RunId, ...]
    ) -> Mapping[RunId, tuple[RuntimeDiagnosticRecord, ...]]:
        self.calls.append(("run_diagnostics", (context_id, run_ids)))
        return {}


@pytest.mark.asyncio
async def test_context_summary_exposes_run_comparison_without_telemetry() -> None:
    """Context summary is a direct host read outside the plugin Bridge union."""
    reads = _Reads()
    provider = ObservabilityQueryProvider(reads)

    result = await provider.context_summary(ContextId("long-context"))

    payload = result.model_dump(mode="json")
    assert payload["runs"] == []
    assert payload["tools"] == {
        "call_count": 0,
        "succeeded_count": 0,
        "failed_count": 0,
        "by_name": [],
    }


@pytest.mark.asyncio
async def test_a_context_summary_reads_no_span_detail() -> None:
    """Context aggregates use recorded facts; spans enrich only Run series."""
    reads = _Reads(with_run=True)
    provider = ObservabilityQueryProvider(reads)

    result = await provider.context_summary(ContextId("long-context"))
    assert tuple(run.run_id for run in result.runs) == (RUN_ID,)
    assert result.run_count == 1
    assert result.step_count == 2

    assert [
        name for name, _ in reads.calls if name in {"trace_detail", "run_spans"}
    ] == []


@pytest.mark.asyncio
async def test_a_run_series_correlates_spans_in_exactly_one_read() -> None:
    reads = _Reads(with_run=True)
    provider = ObservabilityQueryProvider(reads)

    result = await provider.run_series(CONTEXT_ID, RUN_ID)
    assert (
        tuple(step.step_id for step in result.steps) == reads.state.run(RUN_ID).step_ids
    )
    assert all(
        (step.context_id, step.run_id) == (CONTEXT_ID, RUN_ID) for step in result.steps
    )
    assert all(not step.telemetry.retained for step in result.steps)

    names = [name for name, _ in reads.calls]
    assert names.count("diagnostics") == 1
    assert names.count("run_spans") == 1
    assert ("trace_detail", "trace-1") not in reads.calls


@pytest.mark.asyncio
async def test_native_filtered_reads_preserve_exact_owner() -> None:
    reads = _Reads()
    provider = ObservabilityQueryProvider(reads)
    await provider.usage(context_id=CONTEXT_ID, run_id=RUN_ID)
    await provider.traces(context_id=CONTEXT_ID, run_id=RUN_ID, limit=7)
    await provider.attention(context_id=CONTEXT_ID, run_id=RUN_ID, limit=12)
    assert reads.calls == [
        ("usage", (CONTEXT_ID, RUN_ID)),
        ("traces", (CONTEXT_ID, RUN_ID, 7)),
        ("attention", (CONTEXT_ID, RUN_ID, 12)),
    ]
