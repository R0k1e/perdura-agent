"""Runtime facts read at one instant, for the observability page.

Everything here is a live reading or a count over recorded state. Tokens and
cost are deliberately absent: they belong to the usage derivation, which is
their single authority.
"""

from __future__ import annotations

import datetime
from functools import partial
from typing import NamedTuple

import psutil
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ResolvedProcessBoundary,
    resolve_run_file_enforcement_strength,
)
from perdura.abi.observability import (
    RuntimeCodeRunCountersView,
    RuntimeContextCountersView,
    RuntimeInferenceCountersView,
    RuntimeProcessBoundaryView,
    RuntimeProcessView,
    RuntimeStartupView,
    RuntimeStatsView,
    RuntimeStorageView,
)
from perdura.abi.temporal import render_iso_timestamp
from perdura.infra.diagnostics.inference_usage import ContextHistoryPort
from perdura.kernel.context.code_run_state import CodeRunFigures, InferencePhase
from perdura.kernel.context.reads import ContextRows
from perdura.kernel.context.rows import CODE_RUN_RECORD, INFERENCE


async def build_runtime_stats_view(
    runtime: ContextHistoryPort,
    process_boundary: ResolvedProcessBoundary,
    storage: RuntimeStorageView,
    startup: RuntimeStartupView,
) -> RuntimeStatsView:
    """Count what the instance is holding and read what the host is using.

    `file_enforcement` reads `resolve_run_file_enforcement_strength` from the
    resolved guarantee set: `FILESYSTEM_ISOLATION` is STRICT, everything else
    including Linux managed degraded is `DEGRADED_PYTHON_ONLY`.
    """
    now = datetime.datetime.now(datetime.UTC)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    counted = [
        await runtime.read(context_id, partial(_counted, day_start=day_start))
        for context_id in runtime.context_ids()
    ]
    total = _ContextCount(*map(sum, zip(*counted, strict=True))) if counted else _NONE
    return RuntimeStatsView(
        contexts=RuntimeContextCountersView(
            total=len(counted),
            open=total.open,
            closed=len(counted) - total.open,
        ),
        inferences=RuntimeInferenceCountersView(
            running=total.inferences_running,
            suspended=total.inferences_suspended,
            total=total.inferences,
        ),
        code_runs=RuntimeCodeRunCountersView(
            total=total.code_runs,
            running=total.code_runs_running,
            settled_today=total.code_runs_settled_today,
        ),
        process=_read_process_view(),
        process_boundary=_dashboard_process_boundary_view(process_boundary),
        storage=storage,
        startup=startup,
        uptime_seconds=max(0.0, now.timestamp() - _process().create_time()),
        timestamp=render_iso_timestamp(now.timestamp(), timezone_name="UTC"),
    )


class _ContextCount(NamedTuple):
    open: int = 0
    inferences: int = 0
    inferences_running: int = 0
    inferences_suspended: int = 0
    code_runs: int = 0
    code_runs_running: int = 0
    code_runs_settled_today: int = 0


_NONE = _ContextCount()


def _counted(rows: ContextRows, *, day_start: float) -> _ContextCount:
    """What one Context holds, counted without reading what it did."""

    phases = {
        phase: rows.count(INFERENCE, "phase", phase.value) for phase in InferencePhase
    }
    code_runs = rows.figures(CODE_RUN_RECORD, CodeRunFigures)
    return _ContextCount(
        open=int(rows.context.lifecycle is ContextLifecycle.OPEN),
        inferences=sum(phases.values()),
        inferences_running=phases[InferencePhase.QUEUED],
        inferences_suspended=phases[InferencePhase.PAUSED],
        code_runs=len(code_runs),
        code_runs_running=sum(
            run.started_at is not None and run.settled_at is None for run in code_runs
        ),
        code_runs_settled_today=sum(
            run.settled_at is not None and run.settled_at >= day_start
            for run in code_runs
        ),
    )


def _dashboard_process_boundary_view(
    process_boundary: ResolvedProcessBoundary,
) -> RuntimeProcessBoundaryView:
    """Project the resolved boundary, including file-enforcement strength."""

    guarantees = process_boundary.guarantees
    degradation: ProcessBoundaryDegradation | None = process_boundary.degradation
    return RuntimeProcessBoundaryView(
        kind=process_boundary.kind,
        mode=process_boundary.mode,
        isolation_released=process_boundary.isolation_released,
        guarantees=guarantees,
        degradation_code=None if degradation is None else degradation.code,
        degradation_detail=None if degradation is None else degradation.detail,
        file_enforcement=resolve_run_file_enforcement_strength(guarantees),
    )


def _read_process_view() -> RuntimeProcessView:
    """Read this process and its sandbox children as the OS reports them now."""
    process = _process()
    memory = process.memory_info()
    return RuntimeProcessView(
        pid=process.pid,
        rss_bytes=memory.rss,
        vms_bytes=memory.vms,
        cpu_percent=process.cpu_percent(),
        agents_rss_bytes=_children_rss_bytes(process),
        system_total_bytes=psutil.virtual_memory().total,
    )


def read_process_memory() -> tuple[int, int]:
    """This process's resident bytes and the sum over its children."""
    process = _process()
    return process.memory_info().rss, _children_rss_bytes(process)


def _children_rss_bytes(process: psutil.Process) -> int:
    total = 0
    for child in process.children(recursive=True):
        # A child that exits mid-walk contributes nothing; it is not an error.
        try:
            total += child.memory_info().rss
        except psutil.Error:
            continue
    return total


def _process() -> psutil.Process:
    return psutil.Process()


__all__ = ["build_runtime_stats_view", "read_process_memory"]
