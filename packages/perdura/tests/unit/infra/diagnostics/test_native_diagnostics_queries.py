from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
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
from perdura.abi.runtime_diagnostics import RuntimeDiagnosticRecord
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.diagnostics_queries import DiagnosticsQueries
from perdura.infra.diagnostics.observability_query import ObservabilityQueryProvider
from perdura.kernel.context.code_run_state import ContextInferenceOrigin
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.execution.usage import ModelPrices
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
