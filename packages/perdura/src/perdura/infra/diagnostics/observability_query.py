"""Native diagnostic computations over the existing canonical readers."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from functools import partial
from typing import Protocol

from anyio import to_thread
from perdura.abi.execution.run_phase import RunPhase
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.observability import (
    AttentionGroupView,
    ContextObservabilityView,
    InferenceDiagnosticView,
    InferenceObservabilitySummaryView,
    InferenceObservabilityView,
    ObservedInferencePhase,
    OperationStatisticsRowView,
    OperationTotalsView,
    RuntimeStatsView,
    SpanRecord,
    StoreBytesView,
    TraceSummary,
    UsageTotalsView,
    UsageView,
)
from perdura.abi.plugin.provider import UsageMetrics
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import code_run_facts
from perdura.app.code_run_views import stated_operations
from perdura.contracts.dashboard.code_runs import DashboardOperationView
from perdura.infra.telemetry.runtime_diagnostics import SQLiteRuntimeDiagnosticStore
from perdura.kernel.context.code_run_state import (
    ContextInferenceOrigin,
    inference_public_id,
    inference_turn_public_id,
)
from perdura.kernel.context.inference_reading import (
    InferenceReadFacts,
    inference_read_facts,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.usage import (
    iter_inference_usage,
    run_compute_ms,
    total_usage,
)
from perdura.primitive.identities import ContextId, InferenceAddress, RunId


class ObservabilityReadPort(Protocol):
    """Narrow canonical reads required by native diagnostics."""

    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        """The Context root's bytes, its subtree's, and the subtree's size."""
        ...

    async def system_stats(self) -> RuntimeStatsView: ...

    async def usage(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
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

    async def diagnostics(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
    ) -> tuple[RuntimeDiagnosticRecord, ...]: ...

    # Each named Inference's newest diagnostics, as `diagnostics(inference_id=...)`
    # would answer for that Inference alone, read in one round trip.
    async def inference_diagnostics(
        self,
        *,
        context_id: ContextId,
        inference_ids: tuple[InferenceAddress, ...],
        native_inferences: tuple[ContextInferenceOrigin, ...] = (),
    ) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]: ...


class ObservabilityQueryProvider:
    """Compose native diagnostic projections."""

    def __init__(self, reads: ObservabilityReadPort) -> None:
        self._reads = reads

    async def system_stats(self) -> RuntimeStatsView:
        return await self._reads.system_stats()

    async def usage(
        self, *, context_id: ContextId | None, inference_id: InferenceAddress | None
    ) -> UsageView:
        return await self._reads.usage(context_id=context_id, inference_id=inference_id)

    async def attention(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[AttentionGroupView, ...]:
        return await self._reads.attention(
            context_id=context_id, inference_id=inference_id, limit=limit
        )

    async def traces(
        self,
        *,
        context_id: ContextId | None,
        inference_id: InferenceAddress | None,
        limit: int,
    ) -> tuple[TraceSummary, ...]:
        return await self._reads.traces(
            context_id=context_id, inference_id=inference_id, limit=limit
        )

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        return await self._reads.trace_detail(trace_id)

    async def inference_series(
        self, context_id: ContextId, inference_id: InferenceAddress
    ) -> InferenceObservabilityView:
        state = await self._reads.snapshot(context_id)
        inference_id = state.code_runs.canonical_inference_address(inference_id)
        if not any(
            run.inference_id == inference_id for run in inference_read_facts(state)
        ):
            raise ValueError(f"Inference {inference_id} is not in Context {context_id}")
        admission = state.code_runs.inference_for_public_id(inference_id)
        if admission is None:
            diagnostics = await self._reads.diagnostics(
                context_id=context_id, inference_id=inference_id
            )
        else:
            diagnostics = (
                await self._reads.inference_diagnostics(
                    context_id=context_id,
                    inference_ids=(inference_id,),
                    native_inferences=(admission.origin,),
                )
            ).get(inference_id, ())
        return await to_thread.run_sync(
            partial(_inference_view, state, inference_id, diagnostics)
        )

    async def context_summary(self, context_id: ContextId) -> ContextObservabilityView:
        """Compute one Context's execution telemetry.

        Public: this is the sole computation authority behind the host-owned
        `GET /ui-api/v1/contexts/{context_id}/observability` route.
        """
        state = await self._reads.snapshot(context_id)
        storage = await self._reads.context_storage(context_id)
        inference_ids = tuple(run.inference_id for run in inference_read_facts(state))
        native_inferences = tuple(
            admission.origin
            for admission in state.code_runs.admissions
            if admission.lifecycle is not None
        )
        diagnostics = (
            await self._reads.inference_diagnostics(
                context_id=context_id,
                inference_ids=inference_ids,
                native_inferences=native_inferences,
            )
            if inference_ids
            else {}
        )
        return await to_thread.run_sync(
            partial(_context_view, state, diagnostics, storage)
        )


def diagnostic_records_for_executions(
    store: SQLiteRuntimeDiagnosticStore,
    context_id: ContextId,
    inference_ids: tuple[InferenceAddress, ...],
    native_inferences: tuple[ContextInferenceOrigin, ...],
) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
    """Use exact native Operation IDs and only recorded historical Run aliases."""
    native = {inference_public_id(origin): origin for origin in native_inferences}
    old_ids = tuple(
        inference_id
        for inference_id in inference_ids
        if inference_id not in native or native[inference_id].run_id is not None
    )
    historical = (
        store.list_run_records(
            context_id, tuple(RunId(str(identity)) for identity in old_ids)
        )
        if old_ids
        else {}
    )
    if not native:
        return {
            InferenceAddress(str(identity)): records
            for identity, records in historical.items()
        }
    operations = store.list_operation_records(
        context_id, tuple(origin.operation_id for origin in native.values())
    )
    merged: dict[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]] = {}
    for inference_id in inference_ids:
        records = historical.get(RunId(str(inference_id)), ())
        if inference_id in native:
            distinct = {
                record.diagnostic_id: record
                for record in (
                    *records,
                    *operations.get(native[inference_id].operation_id, ()),
                )
            }
            records = tuple(
                sorted(
                    distinct.values(),
                    key=lambda record: (record.occurred_at, record.diagnostic_id),
                    reverse=True,
                )[:500]
            )
        merged[inference_id] = records
    return merged


def _inference_view(
    state: ContextState,
    inference_id: InferenceAddress,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
) -> InferenceObservabilityView:
    facts = tuple(
        fact for fact in code_run_facts(state) if fact.inference_id == inference_id
    )
    run = next(
        item
        for item in inference_read_facts(state)
        if item.inference_id == inference_id
    )
    return InferenceObservabilityView(
        summary=_inference_summary(
            state,
            run,
            facts=facts,
            calls=_model_calls(state, inference_id).get(inference_id, ()),
            diagnostics=diagnostics,
        ),
        diagnostics=tuple(
            InferenceDiagnosticView(
                code=item.code,
                severity=item.severity,
                summary=item.summary,
                occurred_at=item.occurred_at,
                code_run_id=None if item.step_id is None else str(item.step_id),
            )
            for item in diagnostics
        ),
    )


def _context_view(
    state: ContextState,
    diagnostics: Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]],
    storage: tuple[StoreBytesView, StoreBytesView, int],
) -> ContextObservabilityView:
    facts = code_run_facts(state)
    submitted: dict[InferenceAddress | None, list[CodeRunFact]] = defaultdict(list)
    for fact in facts:
        submitted[fact.inference_id].append(fact)
    calls = _model_calls(state, None)
    inferences = tuple(
        _inference_summary(
            state,
            run,
            facts=tuple(submitted.get(run.inference_id, ())),
            calls=calls.get(run.inference_id, ()),
            diagnostics=diagnostics.get(run.inference_id, ()),
        )
        for run in inference_read_facts(state)
    )
    state_bytes, subtree_state_bytes, subtree_context_count = storage
    return ContextObservabilityView(
        context_id=state.record.context_id,
        inference_count=len(inferences),
        code_run_count=len(facts),
        failed_inference_count=sum(
            item.status is ObservedInferencePhase.FAILED for item in inferences
        ),
        failed_code_run_count=sum(fact.failed for fact in facts),
        usage=_usage_totals(
            tuple(usage for items in calls.values() for usage in items)
        ),
        operations=_operation_totals(state, facts),
        warning_count=sum(item.warning_count for item in inferences),
        error_count=sum(item.error_count for item in inferences),
        state_bytes=state_bytes,
        subtree_state_bytes=subtree_state_bytes,
        subtree_context_count=subtree_context_count,
        inferences=inferences,
    )


def _inference_summary(
    state: ContextState,
    run: InferenceReadFacts,
    *,
    facts: tuple[CodeRunFact, ...],
    calls: tuple[UsageMetrics, ...],
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
) -> InferenceObservabilitySummaryView:
    return InferenceObservabilitySummaryView(
        context_id=state.record.context_id,
        inference_id=run.inference_id,
        # The observability view uses waiting for suspended execution and
        # running while a pause is still being settled.
        status=(
            ObservedInferencePhase.WAITING
            if run.phase is RunPhase.PAUSED
            else ObservedInferencePhase.RUNNING
            if run.phase is RunPhase.PAUSING
            else ObservedInferencePhase(run.phase.value)
        ),
        usage=_usage_totals(calls),
        operations=_operation_totals(state, facts),
        compute_ms=run_compute_ms(state, run.inference_id),
        code_run_count=len(facts),
        failed_code_run_count=sum(fact.failed for fact in facts),
        warning_count=_severity_count(diagnostics, RuntimeDiagnosticSeverity.WARNING),
        error_count=_severity_count(diagnostics, RuntimeDiagnosticSeverity.ERROR),
    )


def _severity_count(
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    severity: RuntimeDiagnosticSeverity,
) -> int:
    return sum(item.severity is severity for item in diagnostics)


def _model_calls(
    state: ContextState, inference_id: InferenceAddress | None
) -> dict[InferenceAddress, tuple[UsageMetrics, ...]]:
    """What each model call of every Inference measured, or of one."""

    calls: dict[InferenceAddress, list[UsageMetrics]] = defaultdict(list)
    for record in iter_inference_usage(
        state,
        state.record.context_id,
        run_id=None if inference_id is None else RunId(str(inference_id)),
    ):
        calls[InferenceAddress(str(record.run_id))].append(record.usage)
    turns = (
        state.code_runs.turns
        if inference_id is None
        else state.code_runs.turns_of(inference_id)
    )
    for turn in turns:
        calls[inference_turn_public_id(turn)].append(
            total_usage(tuple(usage for usage in turn.usages if usage is not None))
        )
    return {identity: tuple(usages) for identity, usages in calls.items()}


def _usage_totals(calls: tuple[UsageMetrics, ...]) -> UsageTotalsView:
    totals = total_usage(calls)
    inputs = totals.input_tokens or 0
    cached = totals.cached_input_tokens or 0
    return UsageTotalsView(
        input_tokens=inputs,
        cached_input_tokens=cached,
        cache_write_input_tokens=totals.cache_write_input_tokens or 0,
        uncached_input_tokens=max(0, inputs - cached),
        output_tokens=totals.output_tokens or 0,
        cache_hit_count=sum(bool(usage.cached_input_tokens) for usage in calls),
        cache_hit_rate=cached / inputs if inputs else 0.0,
        total_cost=totals.total_cost,
        cost_basis=totals.cost_basis,
    )


def _operation_totals(
    state: ContextState, facts: Iterable[CodeRunFact]
) -> OperationTotalsView:
    named: dict[str, list[DashboardOperationView]] = defaultdict(list)
    for fact in facts:
        for operation in stated_operations(state, fact):
            if operation.outcome is not None:
                named[operation.name].append(operation)
    rows = tuple(
        _operation_row(name, operations)
        for name, operations in sorted(
            named.items(), key=lambda item: (-len(item[1]), item[0])
        )
    )
    return OperationTotalsView(
        call_count=sum(row.call_count for row in rows),
        succeeded_count=sum(row.succeeded_count for row in rows),
        failed_count=sum(row.failed_count for row in rows),
        by_name=rows,
    )


def _operation_row(
    name: str, operations: list[DashboardOperationView]
) -> OperationStatisticsRowView:
    durations = sorted(operation.duration_ms or 0.0 for operation in operations)
    succeeded = sum(
        operation.outcome is OperationOutcome.SUCCEEDED for operation in operations
    )
    total = math.fsum(durations)
    return OperationStatisticsRowView(
        name=name,
        call_count=len(operations),
        succeeded_count=succeeded,
        failed_count=len(operations) - succeeded,
        total_duration_ms=total,
        mean_duration_ms=total / len(durations),
        p95_duration_ms=durations[math.ceil(len(durations) * 0.95) - 1],
    )


__all__ = ["ObservabilityQueryProvider", "ObservabilityReadPort"]
