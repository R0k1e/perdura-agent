"""Native diagnostic computations over the existing canonical readers."""

from __future__ import annotations

import sys
from collections import OrderedDict
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, fields, is_dataclass, replace
from functools import partial
from typing import Protocol

import anyio
from anyio import to_thread
from anyio.lowlevel import checkpoint
from perdura.abi.execution.syscall import OperationRecord
from perdura.abi.observability import (
    AttentionGroupView,
    ContextObservabilityView,
    ObservedRunPhase,
    ObservedStepTerminalKind,
    RunObservabilitySummaryView,
    RunObservabilityView,
    RuntimeStatsView,
    SpanRecord,
    StepObservationView,
    StepResourceObservationView,
    StepTimingObservationView,
    StepUsageObservationView,
    StoreBytesView,
    TelemetryAvailabilityView,
    TraceSummary,
    UsageTotalsView,
    UsageView,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticRecord,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.diagnostics.observability_measurements import (
    recorded_decision_usage,
    tool_totals,
    usage_observation_view,
    usage_totals_of,
)
from perdura.infra.diagnostics.persisted_run_projection import RunProjectionPersistence
from perdura.infra.diagnostics.run_projection import (
    MeasuredChanges,
    RunProjection,
    affected_steps,
    measure_step,
    model_identities,
    project_rows,
)
from perdura.kernel.context.change_coverage import (
    ContextChangeCursor,
    ContextReadSnapshot,
)
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.agent_prompt import AgentPromptSnapshot
from perdura.kernel.execution.usage import run_compute_ms
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.recorded_prompt import state_assembles_prompt
from perdura.primitive.identities import ContextId, RunId, StepId
from pydantic import BaseModel

_FAILED_STEP_KINDS = frozenset(
    {ObservedStepTerminalKind.FAILED, ObservedStepTerminalKind.ERROR}
)
# The span vocabulary one Step is recorded under. It lives here because this is
# the only reader that correlates spans with Steps; the span store answers
# "which spans belong to this Run" and knows nothing of Step structure.
_STEP_SPAN_NAME = "step"
_PREPARE_SPAN_NAME = "step.prepare"
_DECISION_SPAN_NAME = "step.decision"
_EXECUTE_SPAN_NAME = "step.execute"
_STEP_ID_ATTRIBUTE = "perdura.step_id"
# Reads of one Run projection retried when the Context log moves under a capture.
_CAPTURE_ATTEMPTS = 3

type _RetainedStepSpans = tuple[str, dict[str, SpanRecord]]


@dataclass
class _RunLock:
    lock: anyio.Lock
    users: int = 0


type _StepOverlay = tuple[
    _RetainedStepSpans | None, tuple[RuntimeDiagnosticRecord, ...]
]


@dataclass(frozen=True)
class _CachedRun:
    projection: RunProjection
    view: RunObservabilityView
    overlays: Mapping[StepId, _StepOverlay]
    size: int


def _retained_bytes(value: object, seen: set[int]) -> int:
    identity = id(value)
    if identity in seen:
        return 0
    seen.add(identity)
    size = sys.getsizeof(value)
    if isinstance(value, BaseModel):
        return size + sum(
            _retained_bytes(part, seen)
            for part in (
                value.__dict__,
                value.__pydantic_fields_set__,
                value.__pydantic_private__,
                value.__pydantic_extra__,
            )
        )
    if isinstance(value, Mapping):
        return size + sum(
            _retained_bytes(key, seen) + _retained_bytes(item, seen)
            for key, item in value.items()
        )
    if isinstance(value, tuple | list | set | frozenset):
        return size + sum(_retained_bytes(item, seen) for item in value)
    if is_dataclass(value) and not isinstance(value, type):
        return size + sum(
            _retained_bytes(getattr(value, item.name), seen) for item in fields(value)
        )
    return size


class ObservabilityReadPort(Protocol):
    """Narrow canonical reads required by native diagnostics."""

    async def snapshot(self, context_id: ContextId) -> ContextState: ...

    async def read_snapshot(
        self, context_id: ContextId, after: ContextChangeCursor | None
    ) -> ContextReadSnapshot: ...

    # The prompt of a Step is history, not Context state: this resolves one by
    # identity through `MessageLog.get` on the operation's own request
    # Message. The observability series is a query, so it pays for the
    # Steps it renders and nothing at a Step boundary pays for it.
    async def recorded_prompt(
        self,
        *,
        context_id: ContextId,
        operation: OperationRecord,
        state: ContextState,
    ) -> AgentPromptSnapshot | None: ...

    def model_identity(self, model_id: str) -> tuple[str, str]: ...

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
        run_id: RunId | None,
    ) -> UsageView: ...

    async def attention(
        self,
        *,
        context_id: ContextId | None,
        run_id: RunId | None,
        limit: int,
    ) -> tuple[AttentionGroupView, ...]: ...

    async def traces(
        self,
        *,
        context_id: ContextId | None,
        run_id: RunId | None,
        limit: int,
    ) -> tuple[TraceSummary, ...]: ...

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]: ...

    async def run_spans(
        self,
        *,
        context_id: ContextId,
        run_id: RunId,
    ) -> tuple[SpanRecord, ...]: ...

    async def diagnostics(
        self,
        *,
        context_id: ContextId | None,
        run_id: RunId | None,
    ) -> tuple[RuntimeDiagnosticRecord, ...]: ...

    # Each named Run's newest diagnostics, as `diagnostics(run_id=...)`
    # would answer for that Run alone, read in one round trip.
    async def run_diagnostics(
        self,
        *,
        context_id: ContextId,
        run_ids: tuple[RunId, ...],
    ) -> Mapping[RunId, tuple[RuntimeDiagnosticRecord, ...]]: ...


class ObservabilityQueryProvider:
    """Compose native diagnostic projections."""

    def __init__(
        self,
        reads: ObservabilityReadPort,
        *,
        entry_capacity: int = 32,
        byte_capacity: int = 64 * 1024 * 1024,
        worker_capacity: int = 2,
        persistence: RunProjectionPersistence | None = None,
    ) -> None:
        if min(entry_capacity, byte_capacity, worker_capacity) <= 0:
            raise ValueError("Run projection capacities must be positive")
        self._reads = reads
        self._persistence = persistence
        self._entry_capacity = entry_capacity
        self._byte_capacity = byte_capacity
        self._entries: OrderedDict[tuple[ContextId, RunId], _CachedRun] = OrderedDict()
        self._locks: dict[tuple[ContextId, RunId], _RunLock] = {}
        self._build_slots = anyio.CapacityLimiter(worker_capacity)
        self._workers = anyio.CapacityLimiter(worker_capacity)
        self._worker_capacity = worker_capacity
        self._closing = False

    async def aclose(self) -> None:
        self._closing = True
        borrowers: list[object] = []
        try:
            for _ in range(self._worker_capacity):
                borrower = object()
                await self._build_slots.acquire_on_behalf_of(borrower)
                borrowers.append(borrower)
            self._entries.clear()
        finally:
            self._entries.clear()
            for borrower in borrowers:
                self._build_slots.release_on_behalf_of(borrower)

    async def system_stats(self) -> RuntimeStatsView:
        return await self._reads.system_stats()

    async def usage(
        self, *, context_id: ContextId | None, run_id: RunId | None
    ) -> UsageView:
        return await self._reads.usage(context_id=context_id, run_id=run_id)

    async def attention(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[AttentionGroupView, ...]:
        return await self._reads.attention(
            context_id=context_id, run_id=run_id, limit=limit
        )

    async def traces(
        self, *, context_id: ContextId | None, run_id: RunId | None, limit: int
    ) -> tuple[TraceSummary, ...]:
        return await self._reads.traces(
            context_id=context_id, run_id=run_id, limit=limit
        )

    async def trace_detail(self, trace_id: str) -> tuple[SpanRecord, ...]:
        return await self._reads.trace_detail(trace_id)

    async def run_series(
        self, context_id: ContextId, run_id: RunId
    ) -> RunObservabilityView:
        return await self._run_series(context_id, run_id)

    @asynccontextmanager
    async def _single_flight(self, key: tuple[ContextId, RunId]) -> AsyncIterator[None]:
        lane = self._locks.setdefault(key, _RunLock(anyio.Lock()))
        lane.users += 1
        try:
            async with lane.lock:
                yield
        finally:
            lane.users -= 1
            if lane.users == 0:
                self._locks.pop(key)

    async def _run_series(
        self, context_id: ContextId, run_id: RunId
    ) -> RunObservabilityView:
        key = (context_id, run_id)
        async with self._single_flight(key), self._build_slots:
            if self._closing:
                raise anyio.ClosedResourceError
            persistence = self._persistence
            attempt = 0
            while True:
                try:
                    # Owner admission precedes even reading a cached cursor. Only
                    # the subsequent coherent capture supplies projection inputs.
                    await self._reads.snapshot(context_id)
                    cached = self._entries.get(key)
                    snapshot = await self._reads.read_snapshot(
                        context_id,
                        None if cached is None else cached.projection.cursor,
                    )
                except Exception:
                    for owned in tuple(self._entries):
                        if owned[0] == context_id:
                            del self._entries[owned]
                    raise
                previous = (
                    None
                    if cached is None or snapshot.changes is None
                    else cached.projection
                )
                basis = None
                needs_persist = previous is None or previous.cursor != snapshot.cursor
                if persistence is None or not needs_persist:
                    break
                basis = await persistence.capture(snapshot)
                # A commit between the read and the capture, such as the
                # Context closing after its Run settled, moves the log past
                # this read; read again rather than forgo the stored projection.
                attempt += 1
                if basis is not None or attempt == _CAPTURE_ATTEMPTS:
                    break
            run = snapshot.state.run(run_id)
            if persistence is not None and needs_persist:
                if previous is None and basis is not None:
                    restored = await persistence.load(snapshot, run_id, basis)
                    if restored is not None:
                        previous, snapshot = restored.projection, restored.snapshot
            if previous is not None and previous.rows.keys() - set(run.step_ids):
                previous = None
            affected = await to_thread.run_sync(
                partial(affected_steps, snapshot, run_id, previous),
                limiter=self._workers,
            )
            identities = model_identities(
                snapshot.state, run_id, self._reads.model_identity, previous, affected
            )
            measured = await self._affected_rows(
                snapshot, run_id, previous, affected, identities
            )
            if (
                previous is not None
                and not affected
                and identities == previous.identities
            ):
                projection = replace(previous, cursor=snapshot.cursor)
            else:
                projection = await to_thread.run_sync(
                    partial(
                        project_rows,
                        snapshot,
                        run_id,
                        previous,
                        affected,
                        measured,
                        identities,
                    ),
                    limiter=self._workers,
                )
            diagnostics = await self._reads.diagnostics(
                context_id=context_id, run_id=run_id
            )
            spans = await self._reads.run_spans(context_id=context_id, run_id=run_id)
            staged = await to_thread.run_sync(
                partial(
                    self._render_run,
                    snapshot,
                    run_id,
                    projection,
                    diagnostics,
                    spans,
                    cached,
                ),
                limiter=self._workers,
            )
            # Workers finish under their request's structured lifetime. Pending
            # cancellation is observed before any staged cache result is installed.
            await checkpoint()
            if persistence is not None and basis is not None:
                await persistence.save(snapshot, run_id, projection, basis)
                await checkpoint()
            self._entries.pop(key, None)
            if not self._closing and staged.size <= self._byte_capacity:
                self._entries[key] = staged
            while (
                len(self._entries) > self._entry_capacity
                or sum(entry.size for entry in self._entries.values())
                > self._byte_capacity
            ):
                self._entries.popitem(last=False)
            return staged.view

    async def _affected_rows(
        self,
        snapshot: ContextReadSnapshot,
        run_id: RunId,
        previous: RunProjection | None,
        affected: set[StepId],
        identities: Mapping[str, tuple[str, str]],
    ) -> MeasuredChanges:
        rows: dict[StepId, StepObservationView] = {}
        available = set() if previous is None else set(previous.available)
        predecessor_id: StepId | None = None
        predecessor: AgentPromptSnapshot | None = None
        successor_needed = False

        async def read_prompt(step_id: StepId) -> AgentPromptSnapshot | None:
            decision = snapshot.state.operations.decision_of(step_id)
            if decision is None:
                return None
            return await self._reads.recorded_prompt(
                context_id=snapshot.state.record.context_id,
                operation=decision,
                state=snapshot.state,
            )

        for step in snapshot.state.steps_of(run_id):
            if self._closing:
                raise anyio.ClosedResourceError
            step_id = step.step_id
            if (
                successor_needed
                and previous is not None
                and step_id in previous.available
            ):
                affected.add(step_id)
                successor_needed = False
            if step_id in affected:
                if predecessor_id is not None and predecessor is None:
                    predecessor = await read_prompt(predecessor_id)
                prompt = await read_prompt(step_id)
                rows[step_id] = await to_thread.run_sync(
                    partial(
                        measure_step,
                        snapshot.state,
                        step,
                        prompt,
                        predecessor,
                        identities,
                    ),
                    limiter=self._workers,
                )
                now_available = prompt is not None
                if previous is not None and now_available != (
                    step_id in previous.available
                ):
                    successor_needed = True
                if now_available:
                    available.add(step_id)
                    predecessor_id, predecessor = step_id, prompt
                else:
                    available.discard(step_id)
            elif step_id in available:
                predecessor_id = step_id
                predecessor = (
                    previous.boundary
                    if previous is not None and step_id == previous.boundary_id
                    else None
                )
        return MeasuredChanges(rows, frozenset(available), predecessor_id, predecessor)

    def _render_run(
        self,
        snapshot: ContextReadSnapshot,
        run_id: RunId,
        projection: RunProjection,
        diagnostics: tuple[RuntimeDiagnosticRecord, ...],
        spans: tuple[SpanRecord, ...],
        previous: _CachedRun | None,
    ) -> _CachedRun:
        span_index = _step_span_index(spans)
        by_step: dict[StepId, list[RuntimeDiagnosticRecord]] = {}
        for item in diagnostics:
            if item.step_id is not None:
                by_step.setdefault(item.step_id, []).append(item)
        overlays = {
            step_id: (span_index.get(str(step_id)), tuple(by_step.get(step_id, ())))
            for step_id in projection.rows
        }
        observed: list[StepObservationView] = []
        old_rows = (
            {}
            if previous is None
            else {row.step_id: row for row in previous.view.steps}
        )
        for step in snapshot.state.steps_of(run_id):
            step_id = step.step_id
            row = projection.rows[step_id]
            overlay = overlays[step_id]
            if (
                previous is not None
                and row is previous.projection.rows.get(step_id)
                and overlay == previous.overlays.get(step_id)
            ):
                observed.append(old_rows[step_id])
                continue
            retained, records = overlay
            enriched = self._step_with_telemetry(row, retained)
            observed.append(
                enriched.model_copy(
                    update={
                        "warning_count": sum(
                            item.severity is RuntimeDiagnosticSeverity.WARNING
                            for item in records
                        ),
                        "error_count": sum(
                            item.severity is RuntimeDiagnosticSeverity.ERROR
                            for item in records
                        ),
                        "diagnostics": records,
                    }
                )
            )
        totals = projection.totals
        view = RunObservabilityView(
            summary=RunObservabilitySummaryView(
                context_id=snapshot.state.record.context_id,
                run_id=run_id,
                status=ObservedRunPhase(snapshot.state.run(run_id).phase.value),
                usage=totals.usage.view(),
                tools=totals.tools.view(),
                compute_ms=totals.compute if totals.measured_clocks else None,
                failed_step_count=totals.failed,
                warning_count=sum(
                    item.severity is RuntimeDiagnosticSeverity.WARNING
                    for item in diagnostics
                ),
                error_count=sum(
                    item.severity is RuntimeDiagnosticSeverity.ERROR
                    for item in diagnostics
                ),
            ),
            steps=tuple(observed),
        )
        # The projection's watermark follows even a commit that changed no row.
        unchanged_inputs = (
            previous is not None
            and projection is previous.projection
            and overlays == previous.overlays
        )
        from_position = projection.cursor
        if from_position != snapshot.cursor:
            projection = replace(projection, cursor=snapshot.cursor)
        staged = _CachedRun(projection, view, overlays, 0)
        size = (
            previous.size
            if unchanged_inputs and previous is not None
            else _retained_bytes(staged, set())
        )
        return _CachedRun(projection, view, overlays, size)

    def _step_with_telemetry(
        self,
        step: StepObservationView,
        retained: _RetainedStepSpans | None,
    ) -> StepObservationView:
        if retained is None:
            return step
        trace_id, spans_by_name = retained
        execute = spans_by_name.get(_EXECUTE_SPAN_NAME)
        return step.model_copy(
            update={
                "trace_id": trace_id,
                "timing": StepTimingObservationView(
                    inference_ms=step.timing.inference_ms,
                    execution_ms=step.timing.execution_ms,
                    prepare_ms=_span_duration_ms(spans_by_name.get(_PREPARE_SPAN_NAME)),
                    decision_ms=_span_duration_ms(
                        spans_by_name.get(_DECISION_SPAN_NAME)
                    ),
                ),
                "resources": StepResourceObservationView(
                    user_cpu_ms=_integer_attribute(execute, "sandbox.user_cpu_ms"),
                    system_cpu_ms=_integer_attribute(execute, "sandbox.system_cpu_ms"),
                    max_rss_kb=_integer_attribute(execute, "sandbox.max_rss_kb"),
                ),
                "telemetry": TelemetryAvailabilityView(
                    retained=True,
                    trace_id=trace_id,
                ),
            }
        )

    async def context_summary(self, context_id: ContextId) -> ContextObservabilityView:
        """Compute one Context's execution telemetry.

        Public: this is the sole computation authority behind the host-owned
        `GET /ui-api/v1/contexts/{context_id}/observability` route
        (`perdura.app.context_observability_queries`), reached directly and not
        through the observability plugin's bridge port.
        """
        state = await self._reads.snapshot(context_id)
        (
            state_bytes,
            subtree_state_bytes,
            subtree_context_count,
        ) = await self._reads.context_storage(context_id)
        runs = state.runs
        diagnostics = (
            await self._reads.run_diagnostics(
                context_id=context_id,
                run_ids=tuple(run.invocation.run_id for run in runs),
            )
            if runs
            else {}
        )
        run_summaries: list[RunObservabilitySummaryView] = []
        context_usages: list[StepUsageObservationView] = []
        step_count = 0
        for run in runs:
            steps = state.steps_of(run.invocation.run_id)
            usages = await self._recorded_usages(context_id, state, steps)
            step_count += len(steps)
            context_usages.extend(usages)
            run_summaries.append(
                _run_summary(
                    state,
                    context_id,
                    run.invocation.run_id,
                    usage=usage_totals_of(usages),
                    failed_step_count=sum(
                        1
                        for step in steps
                        if step.terminal is not None
                        and ObservedStepTerminalKind(step.terminal.kind.value)
                        in _FAILED_STEP_KINDS
                    ),
                    diagnostics=diagnostics.get(run.invocation.run_id, ()),
                )
            )
        return ContextObservabilityView(
            context_id=context_id,
            run_count=len(run_summaries),
            step_count=step_count,
            failed_run_count=sum(
                1 for run in run_summaries if run.status is ObservedRunPhase.FAILED
            ),
            failed_step_count=sum(run.failed_step_count for run in run_summaries),
            usage=usage_totals_of(tuple(context_usages)),
            tools=tool_totals(state),
            warning_count=sum(run.warning_count for run in run_summaries),
            error_count=sum(run.error_count for run in run_summaries),
            state_bytes=state_bytes,
            subtree_state_bytes=subtree_state_bytes,
            subtree_context_count=subtree_context_count,
            runs=tuple(run_summaries),
        )

    async def _recorded_usages(
        self,
        context_id: ContextId,
        state: ContextState,
        steps: tuple[StepProjection, ...],
    ) -> tuple[StepUsageObservationView, ...]:
        """The usage each Step's series row states, without its prompt.

        A Step states usage when its decision succeeded and its prompt was
        recorded. Whether a prompt exists is a Context-state question for every
        Step whose record the state assembles; only a Step it cannot assemble
        reads its request Message. The usage figures themselves are the
        operation's own, and the provider identity and prefix fingerprint are
        not part of any total, so neither is resolved here.
        """

        usages: list[StepUsageObservationView] = []
        for step in steps:
            decision = state.operations.decision_of(step.step_id)
            if decision is None:
                continue
            recorded = recorded_decision_usage(decision)
            if recorded is None:
                continue
            if not state_assembles_prompt(step.step_id, state) and (
                await self._reads.recorded_prompt(
                    context_id=context_id, operation=decision, state=state
                )
                is None
            ):
                continue
            usages.append(
                usage_observation_view(
                    recorded[1],
                    provider="",
                    model_name="",
                    stable_prefix_fingerprint="",
                )
            )
        return tuple(usages)


def _run_summary(
    state: ContextState,
    context_id: ContextId,
    run_id: RunId,
    *,
    usage: UsageTotalsView,
    failed_step_count: int,
    diagnostics: tuple[RuntimeDiagnosticRecord, ...],
) -> RunObservabilitySummaryView:
    return RunObservabilitySummaryView(
        context_id=context_id,
        run_id=run_id,
        status=ObservedRunPhase(state.run(run_id).phase.value),
        usage=usage,
        tools=tool_totals(state, run_id=run_id),
        compute_ms=run_compute_ms(state, run_id),
        failed_step_count=failed_step_count,
        warning_count=sum(
            1
            for item in diagnostics
            if item.severity is RuntimeDiagnosticSeverity.WARNING
        ),
        error_count=sum(
            1
            for item in diagnostics
            if item.severity is RuntimeDiagnosticSeverity.ERROR
        ),
    )


__all__ = ["ObservabilityQueryProvider", "ObservabilityReadPort"]


def _step_span_index(
    spans: tuple[SpanRecord, ...],
) -> dict[str, _RetainedStepSpans]:
    """Index one Run's retained spans by the Step each trace recorded."""
    by_trace: dict[str, dict[str, SpanRecord]] = {}
    for span in spans:
        by_trace.setdefault(span.trace_id, {})[span.name] = span
    indexed: dict[str, _RetainedStepSpans] = {}
    for trace_id, spans_by_name in by_trace.items():
        root = spans_by_name.get(_STEP_SPAN_NAME)
        if root is None:
            continue
        step_id = root.attributes.get(_STEP_ID_ATTRIBUTE)
        if not isinstance(step_id, str):
            continue
        indexed[step_id] = (trace_id, spans_by_name)
    return indexed


def _span_duration_ms(span: SpanRecord | None) -> int | None:
    if span is None:
        return None
    return round(span.duration_ns / 1_000_000)


def _integer_attribute(span: SpanRecord | None, name: str) -> int | None:
    if span is None:
        return None
    value = span.attributes.get(name)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return round(value)
