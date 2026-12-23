"""Operator ingress over native diagnostic computations."""

from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from perdura.abi.observability import (
    AttentionGroupView,
    ContextObservabilityView,
    InferenceObservabilityView,
    InstanceUsageReportView,
    ResourceReportView,
    RuntimeStatsView,
    SpanRecord,
    TraceSummary,
    UsageView,
)
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundaryError,
    BoundaryProblem,
    BoundarySourcePlane,
    UnauthenticatedBoundaryError,
    boundary_result,
)
from perdura.app.context_actor_access import ContextAccessDenied
from perdura.app.step_code_runs import recorded_span, recorded_span_name
from perdura.contracts.dashboard.attention import DashboardAttentionListResponse
from perdura.contracts.dashboard.diagnostics import (
    DashboardContextObservabilityView,
    DashboardInferenceObservabilityView,
    DashboardSystemDiagnosticsView,
    DashboardUsageView,
)
from perdura.contracts.dashboard.observability import (
    DashboardInstanceUsageView,
    DashboardResourceReportView,
    DashboardTraceSpanListResponse,
    DashboardTraceSummaryListResponse,
)
from perdura.primitive.identities import ContextId, InferenceAddress
from returns.result import Failure, Result


class DiagnosticsReadPort(Protocol):
    async def system_stats(self) -> RuntimeStatsView: ...
    async def usage(
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> UsageView: ...
    async def attention(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[AttentionGroupView, ...]: ...
    async def traces(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[TraceSummary, ...]: ...
    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]: ...
    async def context_summary(
        self, context_id: ContextId
    ) -> ContextObservabilityView: ...
    async def inference_series(
        self, context_id: ContextId, inference_id: InferenceAddress
    ) -> InferenceObservabilityView: ...


class InstanceReportPort(Protocol):
    async def instance_usage(
        self, *, context_id: ContextId | None, since: float | None
    ) -> InstanceUsageReportView: ...
    async def resources(self, *, since: float | None) -> ResourceReportView: ...


class DiagnosticsApplicationService(Protocol):
    async def system(
        self, call: BoundaryCallContext
    ) -> Result[DashboardSystemDiagnosticsView, BoundaryError]: ...
    async def usage(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
    ) -> Result[DashboardUsageView, BoundaryError]: ...
    async def attention(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> Result[DashboardAttentionListResponse, BoundaryError]: ...
    async def traces(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> Result[DashboardTraceSummaryListResponse, BoundaryError]: ...
    async def trace(
        self, call: BoundaryCallContext, trace_id: str
    ) -> Result[DashboardTraceSpanListResponse, BoundaryError]: ...
    async def context(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextObservabilityView, BoundaryError]: ...
    async def inference(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
    ) -> Result[DashboardInferenceObservabilityView, BoundaryError]: ...

    async def export_inference(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        output: Path,
    ) -> Result[None, BoundaryError]: ...

    async def instance_usage(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        since: float | None,
    ) -> Result[DashboardInstanceUsageView, BoundaryError]: ...

    async def resources(
        self, call: BoundaryCallContext, since: float | None
    ) -> Result[DashboardResourceReportView, BoundaryError]: ...


class DiagnosticsQueries:
    def __init__(
        self,
        reads: DiagnosticsReadPort,
        *,
        instance_reports: InstanceReportPort | None = None,
        write_inference_archive: Callable[
            [ContextId, InferenceAddress, Path], Awaitable[None]
        ]
        | None = None,
    ) -> None:
        self._reads = reads
        self._instance_reports = instance_reports
        self._write_inference_archive = write_inference_archive

    def _reports(self) -> InstanceReportPort:
        if self._instance_reports is None:
            raise ContextAccessDenied("This ingress reads no Instance reports")
        return self._instance_reports

    async def _read[T](
        self, call: BoundaryCallContext, operation: Callable[[], Awaitable[T]]
    ) -> Result[T, BoundaryError]:
        if call.principal_id is None:
            return Failure(
                UnauthenticatedBoundaryError(
                    problem=BoundaryProblem(
                        message="Operator authentication is required"
                    )
                )
            )

        async def authorized() -> T:
            if (
                call.source_plane
                not in {BoundarySourcePlane.DASHBOARD, BoundarySourcePlane.LOCAL_CLI}
                or call.capabilities
            ):
                raise ContextAccessDenied(
                    "Diagnostics require the authenticated operator ingress"
                )
            return await operation()

        return await boundary_result(authorized)

    async def system(
        self, call: BoundaryCallContext
    ) -> Result[DashboardSystemDiagnosticsView, BoundaryError]:
        async def read():
            return DashboardSystemDiagnosticsView(root=await self._reads.system_stats())

        return await self._read(call, read)

    async def usage(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
    ) -> Result[DashboardUsageView, BoundaryError]:
        async def read():
            if inference_id is not None and context_id is None:
                raise ValueError("An Inference filter requires its exact Context")
            return DashboardUsageView(
                root=await self._reads.usage(
                    context_id=context_id, inference_id=inference_id
                )
            )

        return await self._read(call, read)

    async def attention(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> Result[DashboardAttentionListResponse, BoundaryError]:
        async def read():
            if inference_id is not None and context_id is None:
                raise ValueError("An Inference filter requires its exact Context")
            return DashboardAttentionListResponse(
                root=await self._reads.attention(
                    context_id=context_id, inference_id=inference_id, limit=limit
                )
            )

        return await self._read(call, read)

    async def traces(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> Result[DashboardTraceSummaryListResponse, BoundaryError]:
        async def read():
            if inference_id is not None and context_id is None:
                raise ValueError("An Inference filter requires its exact Context")
            return DashboardTraceSummaryListResponse(
                root=tuple(
                    trace.model_copy(
                        update={"root_name": recorded_span_name(trace.root_name)}
                    )
                    for trace in await self._reads.traces(
                        context_id=context_id, inference_id=inference_id, limit=limit
                    )
                )
            )

        return await self._read(call, read)

    async def trace(
        self, call: BoundaryCallContext, trace_id: str
    ) -> Result[DashboardTraceSpanListResponse, BoundaryError]:
        async def read():
            return DashboardTraceSpanListResponse(
                root=tuple(
                    recorded_span(span)
                    for span in await self._reads.trace_detail(trace_id)
                )
            )

        return await self._read(call, read)

    async def context(
        self, call: BoundaryCallContext, context_id: ContextId
    ) -> Result[DashboardContextObservabilityView, BoundaryError]:
        async def read():
            return DashboardContextObservabilityView(
                root=await self._reads.context_summary(context_id)
            )

        return await self._read(call, read)

    async def inference(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
    ) -> Result[DashboardInferenceObservabilityView, BoundaryError]:
        async def read():
            return DashboardInferenceObservabilityView(
                root=await self._reads.inference_series(context_id, inference_id)
            )

        return await self._read(call, read)

    async def export_inference(
        self,
        call: BoundaryCallContext,
        context_id: ContextId,
        inference_id: InferenceAddress,
        output: Path,
    ) -> Result[None, BoundaryError]:
        async def write() -> None:
            if self._write_inference_archive is None:
                raise ContextAccessDenied(
                    "Inference diagnosis export requires the resident Host"
                )
            await self._write_inference_archive(context_id, inference_id, output)

        return await self._read(call, write)

    async def instance_usage(
        self,
        call: BoundaryCallContext,
        context_id: ContextId | None,
        since: float | None,
    ) -> Result[DashboardInstanceUsageView, BoundaryError]:
        async def read():
            return DashboardInstanceUsageView(
                root=await self._reports().instance_usage(
                    context_id=context_id, since=since
                )
            )

        return await self._read(call, read)

    async def resources(
        self, call: BoundaryCallContext, since: float | None
    ) -> Result[DashboardResourceReportView, BoundaryError]:
        async def read():
            return DashboardResourceReportView(
                root=await self._reports().resources(since=since)
            )

        return await self._read(call, read)
