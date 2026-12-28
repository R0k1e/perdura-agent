"""Native diagnostic computations over the existing canonical readers."""

from __future__ import annotations

import math
from bisect import bisect_left
from collections import defaultdict
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from functools import partial
from typing import NamedTuple, Protocol, TypedDict

from anyio import to_thread
from perdura.abi.execution.syscall import OperationOutcome
from perdura.abi.observability import (
    AttentionGroupView,
    ContextObservabilityView,
    FailedModelCallsView,
    InferenceDiagnosticView,
    InferenceObservabilitySummaryView,
    InferenceObservabilityView,
    InstanceUsageHourView,
    InstanceUsageReportView,
    InstanceUsageTotalsView,
    MeasuredCostView,
    ObservedInferencePhase,
    ObservedInferenceTurnStatus,
    ObservedInferenceTurnView,
    OperationStatisticsRowView,
    OperationTotalsView,
    ResourceReportView,
    ResourceSeriesView,
    RuntimeStatsView,
    SpanRecord,
    StoreBytesView,
    TraceSummary,
    UsageTotalsView,
    UsageView,
    WorkspaceUsageView,
)
from perdura.abi.plugin.provider import CostBasis
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.app.code_run_fact import CodeRunFact
from perdura.app.code_run_facts import code_ms, code_run_fact
from perdura.app.code_run_views import stated_operations
from perdura.app.context_actor_access import ContextRuntimeUnavailableError
from perdura.app.inference_prompt_record import inference_prompt_message_id
from perdura.contracts.dashboard.code_runs import DashboardCodeRunStatus
from perdura.infra.telemetry.resource_sampler import ResourceSample
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticFileReader
from perdura.infra.telemetry.usage_file import (
    OutsideCalls,
    UsageBucket,
    UsageSums,
    hour_of,
    usage_sums,
)
from perdura.kernel.context.archived_code_run import ArchivedCodeRunFigures
from perdura.kernel.context.code_run_state import (
    FAILED_REQUEST_FINISH_REASON,
    CodeRunFigures,
    ContextInferenceOrigin,
    InferenceAdmission,
    InferencePhase,
    InferenceTurnRecord,
    TurnFigures,
    inference_public_id,
)
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.request_rows import recorded_requests
from perdura.kernel.context.rows import (
    CODE_RUN_ARCHIVE,
    CODE_RUN_RECORD,
    CODE_RUN_SETTLEMENT,
    INFERENCE,
    OPERATION,
    TURN,
    addressed_inference,
)
from perdura.kernel.context.workspace import workspace_of
from perdura.kernel.execution.usage import (
    JobSpend,
    ModelPrices,
    UsageTally,
    UsageTotal,
    spend_of,
    sum_failed_calls,
    turn_calls,
    turn_duration_ms,
)
from perdura.kernel.instance.context_provisioning import (
    ContextDirectory,
    ContextProvisioningIntent,
    ContextProvisioningPhase,
)
from perdura.kernel.messaging.rows import RowPage, RowReader
from perdura.kernel.operation.records import OperationFigures
from perdura.primitive.identities import ContextId, InferenceAddress, MessageId


class ObservabilityReadPort(Protocol):
    """Narrow canonical reads required by native diagnostics."""

    async def read[AnswerT](
        self, context_id: ContextId, question: Callable[[ContextRows], AnswerT]
    ) -> AnswerT: ...

    async def context_storage(
        self, context_id: ContextId
    ) -> tuple[StoreBytesView, StoreBytesView, int]:
        """The Context root's bytes, its subtree's, and the subtree's size."""
        ...

    async def system_stats(self) -> RuntimeStatsView: ...

    async def model_prices(self) -> ModelPrices: ...

    async def outside_calls(self) -> tuple[OutsideCalls, ...]: ...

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


type _UsageKey = tuple[ContextId, int]


class InstanceReports:
    """Instance usage and resource curves over Contexts, the file pair and samples."""

    def __init__(
        self,
        *,
        reads: ObservabilityReadPort,
        directory: Callable[[], ContextDirectory],
        buckets: Callable[[], Awaitable[Mapping[_UsageKey, UsageBucket]]],
        samples: Callable[[], Awaitable[tuple[ResourceSample, ...]]],
    ) -> None:
        self._reads = reads
        self._directory = directory
        self._buckets = buckets
        self._samples = samples

    async def instance_usage(
        self, *, context_id: ContextId | None, since: float | None
    ) -> InstanceUsageReportView:
        intents = {
            entry.intent.context_id: entry.intent
            for entry in self._directory().entries
            if entry.phase is ContextProvisioningPhase.READY
        }
        if context_id is not None and context_id not in intents:
            raise ValueError(f"Unknown Context: {context_id}")
        unavailable: list[ContextId] = []
        hours: defaultdict[int, list[UsageSums]] = defaultdict(list)
        prices = await self._reads.model_prices()
        outside = () if context_id is not None else await self._reads.outside_calls()
        if since is None:
            outside_tally = UsageTally()
            for made in outside:
                outside_tally.add_calls(made.calls)
            total_tally = UsageTally()
            total_tally.add_totals(outside_tally.totals())
            by_workspace: defaultdict[ContextId, UsageTally] = defaultdict(UsageTally)
            context_counts: defaultdict[ContextId, int] = defaultdict(int)
            for item in intents if context_id is None else (context_id,):
                owner = _workspace_or_root(item, intents)
                try:
                    totals = await self._reads.read(item, _context_usage_totals)
                except ContextRuntimeUnavailableError:
                    unavailable.append(item)
                    continue
                by_workspace[owner].add_totals(totals)
                total_tally.add_totals(totals)
                context_counts[owner] += 1

            def stated_tally(tally: UsageTally) -> InstanceUsageTotalsView:
                spend = tally.spend(prices)
                return InstanceUsageTotalsView(
                    **_spent(spend), total_cost=spend.total_cost
                )

            rows = tuple(
                WorkspaceUsageView(
                    context_id=owner,
                    title=intents[owner].title if owner in intents else None,
                    context_count=count,
                    usage=stated_tally(by_workspace[owner]),
                )
                for owner, count in sorted(context_counts.items())
            )
            total = stated_tally(total_tally)
            outside_usage = (
                None if context_id is not None else stated_tally(outside_tally)
            )
        else:
            start = hour_of(since)
            kept: defaultdict[ContextId | None, list[UsageSums]] = defaultdict(list)
            for made in outside:
                if (hour := hour_of(made.at)) >= start:
                    spent = usage_sums(made.calls, prices)
                    kept[None].append(spent)
                    hours[hour].append(spent)
            for (owner, hour), bucket in (await self._buckets()).items():
                if hour >= start and (context_id is None or owner == context_id):
                    kept[owner].append(bucket)
                    hours[hour].append(bucket)

            def stated_buckets(
                owners: Iterable[ContextId | None],
            ) -> InstanceUsageTotalsView:
                return _bucket_totals(
                    [bucket for owner in owners for bucket in kept[owner]]
                )

            counted = tuple(item for item in kept if item is not None)
            grouped: defaultdict[ContextId, list[ContextId]] = defaultdict(list)
            for item in counted:
                # A Context deleted since its hours were written has no entry left.
                owner = _workspace_or_root(item, intents) if item in intents else item
                grouped[owner].append(item)
            rows = tuple(
                WorkspaceUsageView(
                    context_id=owner,
                    title=intents[owner].title if owner in intents else None,
                    context_count=len(members),
                    usage=stated_buckets(members),
                )
                for owner, members in sorted(grouped.items())
            )
            total = stated_buckets((*counted, None))
            outside_usage = None if context_id is not None else stated_buckets((None,))
        return InstanceUsageReportView(
            since=None if since is None else _iso(hour_of(since)),
            total=total,
            outside_contexts=outside_usage,
            workspaces=rows,
            hours=tuple(
                InstanceUsageHourView(
                    hour_start=_iso(hour), usage=_bucket_totals(items)
                )
                for hour, items in sorted(hours.items())
            ),
            unavailable_context_ids=tuple(unavailable),
        )

    async def resources(self, *, since: float | None) -> ResourceReportView:
        samples = tuple(
            sample
            for sample in await self._samples()
            if since is None or sample.at >= since
        )
        return await to_thread.run_sync(resource_report, samples)


def resource_report(samples: tuple[ResourceSample, ...]) -> ResourceReportView:
    """The first and last value of each quantity and its slope between them."""

    ordered = sorted(samples, key=lambda sample: sample.at)
    spans: dict[tuple[str, str], tuple[float, int, float, int, int]] = {}

    def record(context_id: str, metric: str, at: float, value: int | None) -> None:
        if value is None:
            return
        known = spans.get((context_id, metric))
        spans[context_id, metric] = (
            (at, value, at, value, 1)
            if known is None
            else (known[0], known[1], at, value, known[4] + 1)
        )

    for sample in ordered:
        record("", "host_rss_bytes", sample.at, sample.host_rss_bytes)
        record("", "children_rss_bytes", sample.at, sample.children_rss_bytes)
        record("", "instance_db_bytes", sample.at, sample.instance_db_bytes)
        for context_id, context in sample.contexts.items():
            for metric, value in context:
                record(str(context_id), metric, sample.at, value)
    return ResourceReportView(
        sample_count=len(ordered),
        first_at=_iso(ordered[0].at) if ordered else None,
        last_at=_iso(ordered[-1].at) if ordered else None,
        series=tuple(
            ResourceSeriesView(
                context_id=ContextId(context_id) if context_id else None,
                metric=metric,
                sample_count=count,
                first=first,
                last=last,
                slope_per_hour=None
                if ended <= started
                else (last - first) * 3600 / (ended - started),
            )
            for (context_id, metric), (
                started,
                first,
                ended,
                last,
                count,
            ) in sorted(spans.items())
        ),
    )


def _iso(at: float) -> str:
    return render_iso_timestamp(at, timezone_name="UTC")


def _context_usage_totals(rows: ContextRows) -> tuple[UsageTotal, ...]:
    tally = UsageTally()
    for request in recorded_requests(rows):
        tally.add_calls(request.calls)
    return tally.totals()


def _workspace_or_root(
    context_id: ContextId, intents: Mapping[ContextId, ContextProvisioningIntent]
) -> ContextId:
    """The workspace a Context works for, or Personal above it."""
    chain: list[ContextId] = []
    current: ContextId | None = context_id
    while current is not None and current in intents:
        chain.append(current)
        current = intents[current].parent_context_id
    owner = workspace_of((item, intents[item].layer) for item in chain)
    return chain[-1] if owner is None else owner


class _Spent(TypedDict):
    """What the views of an Instance, a Context and an Inference all state."""

    model_call_count: int
    unmeasured_call_count: int
    failed_calls: FailedModelCallsView
    input_tokens: int
    cached_input_tokens: int
    cache_write_input_tokens: int
    output_tokens: int
    cost_basis: CostBasis
    measured_cost: MeasuredCostView


def _spent(spend: JobSpend) -> _Spent:
    usage = spend.usage
    return {
        "model_call_count": spend.model_calls,
        "unmeasured_call_count": spend.unmeasured_calls,
        "failed_calls": spend.failed,
        "input_tokens": usage.input_tokens or 0,
        "cached_input_tokens": usage.cached_input_tokens or 0,
        "cache_write_input_tokens": usage.cache_write_input_tokens or 0,
        "output_tokens": usage.output_tokens or 0,
        "cost_basis": spend.cost_basis,
        "measured_cost": spend.measured_cost,
    }


def _basis(priced: bool, estimated: bool) -> CostBasis:
    if not priced:
        return CostBasis.NONE
    return CostBasis.ESTIMATED if estimated else CostBasis.PRICE_TABLE


def _sum_known(counts: Iterable[int | None]) -> int | None:
    """The sum, or None when an hour in it was written before it was counted."""
    held = tuple(counts)
    known = tuple(count for count in held if count is not None)
    return sum(known) if len(known) == len(held) else None


def _sum_failed_known(
    views: Iterable[FailedModelCallsView | None],
) -> FailedModelCallsView | None:
    held = tuple(views)
    known = tuple(view for view in held if view is not None)
    return sum_failed_calls(known) if len(known) == len(held) else None


def _sum_measured_cost(costs: Iterable[MeasuredCostView]) -> MeasuredCostView:
    """Add the costs of parts that each hold a measured call."""
    held = tuple(costs)
    known = tuple(cost for cost in held if cost.total_cost is not None)
    if not known or len(known) != len(held):
        return MeasuredCostView()
    stated = tuple(cost.includes_subscription for cost in known)
    return MeasuredCostView(
        total_cost=sum(cost.total_cost or 0.0 for cost in known),
        cost_basis=_basis(
            True, any(cost.cost_basis is CostBasis.ESTIMATED for cost in known)
        ),
        includes_subscription=None if None in stated else any(stated),
    )


def _bucket_totals(buckets: list[UsageSums]) -> InstanceUsageTotalsView:
    calls = sum(bucket.model_calls for bucket in buckets)
    priced = calls > 0 and not any(bucket.unpriced_calls for bucket in buckets)
    return InstanceUsageTotalsView(
        model_call_count=calls,
        unmeasured_call_count=_sum_known(bucket.unmeasured_calls for bucket in buckets),
        failed_calls=_sum_failed_known(bucket.failed_calls for bucket in buckets),
        input_tokens=sum(bucket.input_tokens for bucket in buckets),
        cached_input_tokens=sum(bucket.cached_input_tokens for bucket in buckets),
        cache_write_input_tokens=sum(
            bucket.cache_write_input_tokens for bucket in buckets
        ),
        output_tokens=sum(bucket.output_tokens for bucket in buckets),
        total_cost=sum(bucket.priced_cost for bucket in buckets) if priced else None,
        cost_basis=_basis(priced, any(bucket.estimated for bucket in buckets)),
        measured_cost=_sum_measured_cost(
            bucket.measured_cost
            for bucket in buckets
            if bucket.model_calls > (bucket.unmeasured_calls or 0)
        ),
    )


def _require_page_limit(limit: int) -> None:
    if not 1 <= limit <= 500:
        raise ValueError("A page limit must be between 1 and 500")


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
        self,
        context_id: ContextId,
        inference_id: InferenceAddress,
        *,
        after: int | None = None,
        limit: int = 200,
    ) -> InferenceObservabilityView:
        _require_page_limit(limit)
        work, turns, total_turns, next_after = await self._reads.read(
            context_id,
            partial(
                _inference_work, inference_id=inference_id, after=after, limit=limit
            ),
        )
        if work is None:
            return InferenceObservabilityView(
                summary=None,
                diagnostics=(),
                turns=turns,
                total_turns=total_turns,
                next_after=next_after,
            )
        prices = await self._reads.model_prices()
        shown = work.inference_id
        diagnostics = (
            await self._reads.inference_diagnostics(
                context_id=context_id,
                inference_ids=(shown,),
                native_inferences=(work.admission.origin,),
            )
        ).get(shown, ())
        return InferenceObservabilityView(
            summary=_inference_summary(work, diagnostics, prices=prices),
            diagnostics=tuple(
                InferenceDiagnosticView(
                    code=item.code,
                    severity=item.severity,
                    summary=item.summary,
                    occurred_at=item.occurred_at,
                    code_run_id=item.code_run_id,
                )
                for item in diagnostics
            ),
            turns=turns,
            total_turns=total_turns,
            next_after=next_after,
        )

    async def context_summary(
        self,
        context_id: ContextId,
        *,
        after: int | None = None,
        limit: int | None = None,
    ) -> ContextObservabilityView:
        """Compute one Context's execution telemetry.

        Public: this is the sole computation authority behind the host-owned
        `GET /ui-api/v1/contexts/{context_id}/observability` route.
        """
        if limit is not None:
            _require_page_limit(limit)
        works, others = await self._reads.read(context_id, _context_work)
        prices = await self._reads.model_prices()
        storage = await self._reads.context_storage(context_id)
        diagnostics = (
            await self._reads.inference_diagnostics(
                context_id=context_id,
                inference_ids=tuple(work.inference_id for work in works),
                native_inferences=tuple(work.admission.origin for work in works),
            )
            if works
            else {}
        )
        return await to_thread.run_sync(
            partial(
                _context_view,
                context_id,
                works,
                others,
                diagnostics,
                storage,
                prices=prices,
                after=after,
                limit=limit,
            )
        )


def diagnostic_records_for_executions(
    store: RuntimeDiagnosticFileReader,
    context_id: ContextId,
    inference_ids: tuple[InferenceAddress, ...],
    native_inferences: tuple[ContextInferenceOrigin, ...],
) -> Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]]:
    """Records naming each Inference, and those of its exact native Operation."""
    native = {inference_public_id(origin): origin for origin in native_inferences}
    recorded = store.list_inference_records(context_id, inference_ids)
    if not native:
        return recorded
    operations = store.list_operation_records(
        context_id, tuple(origin.operation_id for origin in native.values())
    )
    merged: dict[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]] = {}
    for inference_id in inference_ids:
        records = recorded.get(inference_id, ())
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


class _Call(NamedTuple):
    """One settled call of code: what an Operation total counts."""

    name: str
    succeeded: bool
    duration_ms: float


@dataclass
class _CodeWork:
    """What code ran and called, for one Inference or for none."""

    code_runs: int = 0
    failed: int = 0
    code_ms: list[int] = field(default_factory=list)
    calls: list[_Call] = field(default_factory=list)


@dataclass
class _InferenceWork(_CodeWork):
    """One Inference: its lifecycle, its model requests and its code."""

    admission: InferenceAdmission = field(kw_only=True)
    spent: UsageTally = field(default_factory=UsageTally)
    model_ms: list[int] = field(default_factory=list)

    @property
    def inference_id(self) -> InferenceAddress:
        return inference_public_id(self.admission.origin)


_CODE_RUN_TURN_STATUS: Mapping[DashboardCodeRunStatus, ObservedInferenceTurnStatus] = {
    DashboardCodeRunStatus.QUEUED: ObservedInferenceTurnStatus.RUNNING,
    DashboardCodeRunStatus.RUNNING: ObservedInferenceTurnStatus.RUNNING,
    DashboardCodeRunStatus.SUCCEEDED: ObservedInferenceTurnStatus.SUCCEEDED,
    DashboardCodeRunStatus.FAILED: ObservedInferenceTurnStatus.FAILED,
    DashboardCodeRunStatus.CANCELLED: ObservedInferenceTurnStatus.CANCELLED,
    DashboardCodeRunStatus.INTERRUPTED: ObservedInferenceTurnStatus.INTERRUPTED,
    DashboardCodeRunStatus.NEEDS_DECISION: ObservedInferenceTurnStatus.NEEDS_DECISION,
}


class _CodeRunTurnDetail(NamedTuple):
    code_ms: int | None
    status: ObservedInferenceTurnStatus
    number: int
    title: str | None
    error: str | None
    operation_count: int
    failed_operation_count: int


def _turn_status(
    turn: InferenceTurnRecord,
    admission: InferenceAdmission,
    code_run: _CodeRunTurnDetail | None,
) -> ObservedInferenceTurnStatus:
    if code_run is not None:
        return code_run.status
    if turn.finish_reason == FAILED_REQUEST_FINISH_REASON:
        lifecycle = admission.lifecycle
        if lifecycle is not None and lifecycle.phase is InferencePhase.CANCELLED:
            return ObservedInferenceTurnStatus.CANCELLED
        return ObservedInferenceTurnStatus.FAILED
    return ObservedInferenceTurnStatus.SUCCEEDED


def _observed_turn(
    turn: InferenceTurnRecord,
    admission: InferenceAdmission,
    code_runs: Mapping[str, _CodeRunTurnDetail],
) -> ObservedInferenceTurnView:
    spend = spend_of(turn_calls(turn))
    usage = spend.usage
    code_run = (
        None if turn.code_run_id is None else code_runs.get(str(turn.code_run_id))
    )
    status = _turn_status(turn, admission, code_run)
    error = None if code_run is None else code_run.error
    if (
        error is None
        and status is ObservedInferenceTurnStatus.FAILED
        and admission.lifecycle is not None
        and admission.lifecycle.failure is not None
    ):
        error = admission.lifecycle.failure.developer.summary
    return ObservedInferenceTurnView(
        turn=turn.turn,
        status=status,
        input_tokens=usage.input_tokens,
        cached_input_tokens=usage.cached_input_tokens,
        cache_write_input_tokens=usage.cache_write_input_tokens,
        uncached_input_tokens=usage.uncached_input_tokens,
        output_tokens=usage.output_tokens,
        model_ms=turn_duration_ms(turn),
        code_ms=None if code_run is None else code_run.code_ms,
        code_run_id=None if turn.code_run_id is None else str(turn.code_run_id),
        code_run_number=None if code_run is None else code_run.number,
        code_run_title=None if code_run is None else code_run.title,
        error=error,
        operation_count=0 if code_run is None else code_run.operation_count,
        failed_operation_count=(
            0 if code_run is None else code_run.failed_operation_count
        ),
    )


def _code_run_turn_detail(
    rows: RowReader, code_run_id: str
) -> _CodeRunTurnDetail | None:
    record = rows.get(CODE_RUN_RECORD, code_run_id)
    if record is None:
        return None
    fact = code_run_fact(rows, record)
    calls = tuple(_stated_calls(rows, fact))
    return _CodeRunTurnDetail(
        code_ms=fact.execution_ms,
        status=_CODE_RUN_TURN_STATUS[fact.status],
        number=fact.number,
        title=fact.title,
        error=fact.error,
        operation_count=len(calls),
        failed_operation_count=sum(not call.succeeded for call in calls),
    )


def _turn_keys(
    rows: RowReader, admission: InferenceAdmission
) -> tuple[tuple[int, tuple[str, ...]], ...]:
    identity = str(admission.origin.operation_id)
    recorded = rows.keys(TURN, "inference", identity)
    if admission.origin.run_id is None:
        return recorded
    legacy = rows.keys(TURN, "legacy_run", str(admission.origin.run_id))
    if not legacy:
        return recorded
    merged: dict[tuple[str, ...], int] = {key: num for num, key in recorded}
    for num, key in legacy:
        merged.setdefault(key, num)
    return tuple(
        sorted(((num, key) for key, num in merged.items()), key=lambda e: e[0])
    )


def _trailing_turn(
    rows: RowReader,
    admission: InferenceAdmission,
    recorded: tuple[tuple[int, tuple[str, ...]], ...],
    code_runs: Mapping[str, _CodeRunTurnDetail],
) -> ObservedInferenceTurnView | None:
    """An active, failed or cancelled execution's unrecorded turn, when one exists."""

    lifecycle = admission.lifecycle
    phase = InferencePhase.QUEUED if lifecycle is None else lifecycle.phase
    if phase is InferencePhase.QUEUED:
        if recorded:
            last = rows.get(TURN, *recorded[-1][1])
            if last is not None:
                if last.code_run_id is not None:
                    last_code = code_runs.get(
                        str(last.code_run_id)
                    ) or _code_run_turn_detail(rows, str(last.code_run_id))
                    if (
                        last_code is not None
                        and last_code.status is ObservedInferenceTurnStatus.RUNNING
                    ):
                        return None
                return ObservedInferenceTurnView(
                    turn=last.turn + 1,
                    status=ObservedInferenceTurnStatus.RUNNING,
                )
        return ObservedInferenceTurnView(
            turn=0,
            status=ObservedInferenceTurnStatus.RUNNING,
        )
    if not recorded and phase in {InferencePhase.FAILED, InferencePhase.CANCELLED}:
        return ObservedInferenceTurnView(
            turn=0,
            status=(
                ObservedInferenceTurnStatus.FAILED
                if phase is InferencePhase.FAILED
                else ObservedInferenceTurnStatus.CANCELLED
            ),
            error=(
                None
                if lifecycle is None or lifecycle.failure is None
                else lifecycle.failure.developer.summary
            ),
        )
    return None


def _inference_totals(rows: RowReader, admission: InferenceAdmission) -> _InferenceWork:
    """Sum one Inference's totals from figures without decoding every turn or CodeRun."""

    op_id = admission.origin.operation_id
    run_id = admission.origin.run_id
    work = _InferenceWork(admission=admission)
    for request in recorded_requests(rows, work.inference_id):
        work.spent.add_calls(request.calls)
    for turn in rows.figures(TURN, TurnFigures):
        if turn.inference_id == op_id or (run_id is not None and turn.run_id == run_id):
            _add_turns(work, (turn,))
    failed = {
        code_run_id
        for _number, (code_run_id,) in rows.keys(CODE_RUN_SETTLEMENT, "failed", "1")
    }
    archived = {
        archive.code_run_id: archive
        for archive in rows.figures(CODE_RUN_ARCHIVE, ArchivedCodeRunFigures)
    }
    runs = tuple(
        run
        for run in rows.figures(CODE_RUN_RECORD, CodeRunFigures)
        if run.inference_id == op_id
    )
    claim_ids = {run.claim_id for run in runs if run.claim_id is not None}
    calls_by_claim: dict[MessageId, list[OperationFigures]] = defaultdict(list)
    if claim_ids:
        for call in rows.figures(OPERATION, OperationFigures):
            if call.claim_id in claim_ids:
                calls_by_claim[call.claim_id].append(call)
    for run in runs:
        archive = archived.get(run.code_run_id)
        _add_code_run(
            work,
            code_ms(run, archive),
            failed=str(run.code_run_id) in failed,
        )
        if archive is not None:
            work.calls.extend(
                _archived_figured_calls(
                    archive,
                    () if run.claim_id is None else calls_by_claim[run.claim_id],
                )
            )
        elif run.claim_id is not None:
            work.calls.extend(_figured_calls(calls_by_claim[run.claim_id]))
    return work


def _turn_sizes(
    rows: ContextRows,
    page: tuple[InferenceTurnRecord, ...],
    previous: InferenceTurnRecord | None,
) -> dict[int, dict[str, int]]:
    turns = page if previous is None else (previous, *page)
    ids = {
        inference_prompt_message_id(
            context_id=rows.context.context_id,
            run_id=turn.run_id,
            inference_id=turn.inference_id,
            turn=turn.turn,
            requested_at=turn.requested_at,
        ): turn.turn
        for turn in turns
        if turn.requested_at is not None
    }
    return {ids[key]: sizes for key, sizes in rows.prompt_sections(tuple(ids)).items()}


def _inference_work(
    rows: ContextRows,
    *,
    inference_id: InferenceAddress,
    after: int | None,
    limit: int,
) -> tuple[
    _InferenceWork | None, tuple[ObservedInferenceTurnView, ...], int, int | None
]:
    """Read one page of an Inference's turns; compute full totals on the first page only."""

    admission = addressed_inference(rows, inference_id)
    if admission is None:
        raise ValueError(
            f"Inference {inference_id} is not in Context {rows.context.context_id}"
        )
    identity = str(admission.origin.operation_id)
    recorded = _turn_keys(rows, admission)
    if after is None:
        start = 0
    else:

        def follows(entry: tuple[int, tuple[str, ...]]) -> bool:
            turn = rows.get(TURN, *entry[1])
            return turn is not None and turn.turn > after

        start = bisect_left(recorded, True, key=follows)

    if admission.origin.run_id is None:
        begun = None if start < 2 else recorded[start - 2][0]
        window = tuple(
            turn
            for _number, turn in rows.page(
                TURN,
                RowPage(
                    lookup=("inference", identity),
                    after=begun,
                    limit=limit + int(start > 0),
                ),
            )
        )
    else:
        window = tuple(
            turn
            for _number, key in recorded[max(0, start - 1) : start + limit]
            if (turn := rows.get(TURN, *key)) is not None
        )

    previous = window[0] if start and window else None
    page_turns = window[1:] if start else window
    code_run_details: dict[str, _CodeRunTurnDetail] = {}
    for turn in page_turns:
        if turn.code_run_id is not None:
            key = str(turn.code_run_id)
            if key not in code_run_details:
                detail = _code_run_turn_detail(rows, key)
                if detail is not None:
                    code_run_details[key] = detail

    trailing = _trailing_turn(rows, admission, recorded, code_run_details)
    total_turns = len(recorded) + (0 if trailing is None else 1)
    shown = [_observed_turn(turn, admission, code_run_details) for turn in page_turns]
    sizes = _turn_sizes(rows, page_turns, previous)
    for index, turn in enumerate(shown):
        current = sizes.get(turn.turn)
        prior = sizes.get(turn.turn - 1)
        changes = (
            None
            if current is None or prior is None
            else {
                key: current.get(key, 0) - prior.get(key, 0)
                for key in dict.fromkeys((*current, *prior))
            }
        )
        shown[index] = turn.model_copy(
            update={"sections": current, "section_changes": changes}
        )
    included_trailing = False
    if (
        trailing is not None
        and len(shown) < limit
        and (after is None or trailing.turn > after)
    ):
        shown.append(trailing)
        included_trailing = True
    has_more = (start + len(page_turns) < len(recorded)) or (
        trailing is not None
        and not included_trailing
        and (after is None or trailing.turn > after)
    )
    next_after = shown[-1].turn if has_more and shown else None
    work = _inference_totals(rows, admission) if after is None else None
    return work, tuple(shown), total_turns, next_after


def _context_work(
    rows: ContextRows,
) -> tuple[tuple[_InferenceWork, ...], _CodeWork]:
    """What every Inference did, and what code no Inference submitted did.

    Sums read figures, never the rows they stand beside.
    """

    works = {
        admission.origin.operation_id: _InferenceWork(admission=admission)
        for _number, admission in rows.sound(INFERENCE, RowPage())
    }
    others = _CodeWork()
    by_address = {work.inference_id: work for work in works.values()}
    for request in recorded_requests(rows):
        # The work of an Inference whose row is damaged is counted for no one.
        if (asked := by_address.get(request.inference_id)) is not None:
            asked.spent.add_calls(request.calls)
    for turn in rows.figures(TURN, TurnFigures):
        if (took := works.get(turn.inference_id)) is not None:
            _add_turns(took, (turn,))
    failed = {
        code_run_id
        for _number, (code_run_id,) in rows.keys(CODE_RUN_SETTLEMENT, "failed", "1")
    }
    archived = {
        archive.code_run_id: archive
        for archive in rows.figures(CODE_RUN_ARCHIVE, ArchivedCodeRunFigures)
    }
    calls: dict[MessageId, list[OperationFigures]] = defaultdict(list)
    for call in rows.figures(OPERATION, OperationFigures):
        calls[call.claim_id].append(call)
    for run in rows.figures(CODE_RUN_RECORD, CodeRunFigures):
        work = (
            others if run.inference_id is None else works.get(run.inference_id, others)
        )
        archive = archived.get(run.code_run_id)
        _add_code_run(
            work,
            code_ms(run, archive),
            # A notice of a damaged row is the Host's, no failed code of the Agent.
            failed=run.unreadable is None and str(run.code_run_id) in failed,
        )
        if archive is not None:
            work.calls.extend(
                _archived_figured_calls(
                    archive,
                    () if run.claim_id is None else calls[run.claim_id],
                )
            )
        elif run.claim_id is not None:
            work.calls.extend(_figured_calls(calls[run.claim_id]))
    return tuple(works.values()), others


def _add_turns(
    work: _InferenceWork, turns: Iterable[InferenceTurnRecord | TurnFigures]
) -> None:
    work.model_ms.extend(
        spent for turn in turns if (spent := turn_duration_ms(turn)) is not None
    )


def _add_code_run(work: _CodeWork, spent: int | None, *, failed: bool) -> None:
    work.code_runs += 1
    work.failed += failed
    if spent is not None:
        work.code_ms.append(spent)


def _stated_calls(rows: RowReader, fact: CodeRunFact) -> Iterator[_Call]:
    for operation in stated_operations(rows, fact):
        if operation.outcome is not None:
            yield _Call(
                operation.name,
                operation.outcome is OperationOutcome.SUCCEEDED,
                operation.duration_ms or 0.0,
            )


def _archived_figured_calls(
    archive: ArchivedCodeRunFigures, calls: Iterable[OperationFigures]
) -> Iterator[_Call]:
    """The calls of one released CodeRun, from its archive and operation figures."""

    recorded = frozenset(call.key for call in archive.tool_calls)
    for call in archive.tool_calls:
        yield _Call(call.name, not call.failed, call.duration_ms)
    unattributed = [
        call
        for call in calls
        if call.archived_tool
        and (call.invocation_key is None or call.invocation_key not in recorded)
    ]
    yield from _figured_calls(unattributed)


def _figured_calls(calls: Iterable[OperationFigures]) -> Iterator[_Call]:
    """The calls of one CodeRun, each once, as `stated_operations` states them."""

    held = tuple(calls)
    raised = {call.invocation_key for call in held if not call.reports_outcome}
    for call in held:
        if call.outcome is None or call.terminal_at is None:
            continue
        if call.reports_outcome and call.invocation_key in raised:
            continue
        yield _Call(
            call.name,
            call.outcome is OperationOutcome.SUCCEEDED,
            float(max(0, round((call.terminal_at - call.requested_at) * 1000))),
        )


def _sum_measured(durations: Iterable[int]) -> int | None:
    held = tuple(durations)
    return sum(held) if held else None


def _context_view(
    context_id: ContextId,
    works: tuple[_InferenceWork, ...],
    others: _CodeWork,
    diagnostics: Mapping[InferenceAddress, tuple[RuntimeDiagnosticRecord, ...]],
    storage: tuple[StoreBytesView, StoreBytesView, int],
    *,
    prices: ModelPrices,
    after: int | None,
    limit: int | None,
) -> ContextObservabilityView:
    total = UsageTally()
    for work in works:
        total.add_totals(work.spent.totals())
    inferences = tuple(
        _inference_summary(work, diagnostics.get(work.inference_id, ()), prices=prices)
        for work in works
    )
    start = 0 if after is None else after + 1
    shown = inferences[start:] if limit is None else inferences[start : start + limit]
    next_after = (
        start + len(shown) - 1
        if limit is not None and start + len(shown) < len(inferences)
        else None
    )
    state_bytes, subtree_state_bytes, subtree_context_count = storage
    return ContextObservabilityView(
        context_id=context_id,
        inference_count=len(inferences),
        code_run_count=sum(work.code_runs for work in (*works, others)),
        failed_inference_count=sum(
            item.status is ObservedInferencePhase.FAILED for item in inferences
        ),
        failed_code_run_count=sum(work.failed for work in (*works, others)),
        usage=_usage_totals(total.spend(prices)),
        operations=_operation_totals(
            call for work in (*works, others) for call in work.calls
        ),
        model_ms=_sum_measured(ms for work in works for ms in work.model_ms),
        code_ms=_sum_measured(ms for work in (*works, others) for ms in work.code_ms),
        warning_count=sum(item.warning_count for item in inferences),
        error_count=sum(item.error_count for item in inferences),
        state_bytes=state_bytes,
        subtree_state_bytes=subtree_state_bytes,
        subtree_context_count=subtree_context_count,
        inferences=shown,
        next_after=next_after,
    )


def _inference_summary(
    work: _InferenceWork,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    *,
    prices: ModelPrices,
) -> InferenceObservabilitySummaryView:
    lifecycle = work.admission.lifecycle
    phase = InferencePhase.QUEUED if lifecycle is None else lifecycle.phase
    model_ms = _sum_measured(work.model_ms)
    code_ms = _sum_measured(work.code_ms)
    compute_ms = (
        None
        if model_ms is None and code_ms is None
        else (model_ms or 0) + (code_ms or 0)
    )
    return InferenceObservabilitySummaryView(
        context_id=work.admission.context_id,
        inference_id=work.inference_id,
        # The observability view uses waiting for suspended execution.
        status=ObservedInferencePhase.WAITING
        if phase is InferencePhase.PAUSED
        else ObservedInferencePhase(phase.value),
        admitted_at=float(work.admission.admitted_at),
        usage=_usage_totals(work.spent.spend(prices)),
        operations=_operation_totals(work.calls),
        # None means nothing was measured, which differs from measuring zero.
        compute_ms=compute_ms,
        model_ms=model_ms,
        code_ms=code_ms,
        code_run_count=work.code_runs,
        failed_code_run_count=work.failed,
        warning_count=_severity_count(diagnostics, RuntimeDiagnosticSeverity.WARNING),
        error_count=_severity_count(diagnostics, RuntimeDiagnosticSeverity.ERROR),
    )


def _severity_count(
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
    severity: RuntimeDiagnosticSeverity,
) -> int:
    return sum(item.severity is severity for item in diagnostics)


def _usage_totals(spend: JobSpend) -> UsageTotalsView:
    return UsageTotalsView(
        **_spent(spend),
        uncached_input_tokens=spend.usage.uncached_input_tokens or 0,
        cache_hit_count=spend.cache_hits,
        cache_hit_rate=spend.usage.cache_hit_rate or 0.0,
        total_cost=spend.total_cost or 0.0,
        includes_subscription=spend.includes_subscription,
    )


def _operation_totals(calls: Iterable[_Call]) -> OperationTotalsView:
    named: dict[str, list[_Call]] = defaultdict(list)
    for call in calls:
        named[call.name].append(call)
    rows = tuple(
        _operation_row(name, held)
        for name, held in sorted(
            named.items(), key=lambda item: (-len(item[1]), item[0])
        )
    )
    return OperationTotalsView(
        call_count=sum(row.call_count for row in rows),
        succeeded_count=sum(row.succeeded_count for row in rows),
        failed_count=sum(row.failed_count for row in rows),
        by_name=rows,
    )


def _operation_row(name: str, calls: list[_Call]) -> OperationStatisticsRowView:
    durations = sorted(call.duration_ms for call in calls)
    succeeded = sum(call.succeeded for call in calls)
    total = math.fsum(durations)
    return OperationStatisticsRowView(
        name=name,
        call_count=len(calls),
        succeeded_count=succeeded,
        failed_count=len(calls) - succeeded,
        total_duration_ms=total,
        mean_duration_ms=total / len(durations),
        p95_duration_ms=durations[math.ceil(len(durations) * 0.95) - 1],
    )


__all__ = ["ObservabilityQueryProvider", "ObservabilityReadPort"]
