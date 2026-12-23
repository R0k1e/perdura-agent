"""Runtime facts read at one instant, for the observability page.

Everything here is a live reading or a count over recorded state. Tokens and
cost are deliberately absent: they belong to the usage derivation, which is
their single authority.
"""

from __future__ import annotations

import datetime

import psutil
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ResolvedProcessBoundary,
    resolve_run_file_enforcement_strength,
)
from perdura.abi.execution.run_phase import RunPhase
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
from perdura.app.code_run_facts import code_run_facts
from perdura.infra.diagnostics.inference_usage import ContextHistoryPort
from perdura.kernel.context.code_run_state import (
    inference_public_id,
)
from perdura.kernel.context.inference_reading import inference_read_facts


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
    open_contexts = 0
    closed_contexts = 0
    inferences_running = 0
    inferences_suspended = 0
    inferences_total = 0
    code_runs_total = 0
    code_runs_running = 0
    code_runs_settled_today = 0
    context_total = 0
    for context_id in runtime.context_ids():
        state = await runtime.snapshot(context_id)
        context_total += 1
        if state.record.lifecycle is ContextLifecycle.OPEN:
            open_contexts += 1
        else:
            closed_contexts += 1
        active = state.code_runs.active_inference()
        for run in inference_read_facts(state):
            inferences_total += 1
            if (
                active is not None
                and run.inference_id == inference_public_id(active.origin)
            ) or run.phase in {
                RunPhase.RUNNING,
                RunPhase.PAUSING,
                RunPhase.CANCELLING,
            }:
                inferences_running += 1
            if run.phase in {RunPhase.WAITING, RunPhase.PAUSED}:
                inferences_suspended += 1
        for fact in code_run_facts(state):
            code_runs_total += 1
            if fact.settled_at is None:
                code_runs_running += fact.started_at is not None
            elif fact.settled_at >= day_start:
                code_runs_settled_today += 1
    return RuntimeStatsView(
        contexts=RuntimeContextCountersView(
            total=context_total,
            open=open_contexts,
            closed=closed_contexts,
        ),
        inferences=RuntimeInferenceCountersView(
            running=inferences_running,
            suspended=inferences_suspended,
            total=inferences_total,
        ),
        code_runs=RuntimeCodeRunCountersView(
            total=code_runs_total,
            running=code_runs_running,
            settled_today=code_runs_settled_today,
        ),
        process=_read_process_view(),
        process_boundary=_dashboard_process_boundary_view(process_boundary),
        storage=storage,
        startup=startup,
        uptime_seconds=max(0.0, now.timestamp() - _process().create_time()),
        timestamp=render_iso_timestamp(now.timestamp(), timezone_name="UTC"),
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
