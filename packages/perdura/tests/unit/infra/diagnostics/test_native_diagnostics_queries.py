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
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.state import ContextState
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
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
async def test_context_summary_exposes_run_comparison_without_telemetry() -> None:
    """Context summary is a direct host read outside the plugin Bridge union."""
    reads = _Reads()
    provider = ObservabilityQueryProvider(reads)

    result = await provider.context_summary(ContextId("long-context"))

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
