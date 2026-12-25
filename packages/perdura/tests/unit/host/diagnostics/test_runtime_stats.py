"""Behavior of the runtime stats the observability page reads."""

from __future__ import annotations

import datetime
from pathlib import Path

import pytest
from helpers.histories_on_rows import Instance, open_worked_context
from perdura.abi.execution.process_boundary import (
    FileEnforcementStrength,
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.observability import (
    RuntimeStartupPhaseName,
    RuntimeStartupPhaseView,
    RuntimeStartupView,
    RuntimeStorageView,
    StoreBytesView,
)
from perdura.abi.plugin.provider_usage import UsageMetrics
from perdura.infra.diagnostics.runtime_stats import build_runtime_stats_view

_BOUNDARY = ResolvedProcessBoundary(
    kind=ProcessBoundaryKind.BWRAP,
    guarantees=(ProcessBoundaryGuarantee.PID_NAMESPACE,),
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


_SAMPLED = "2026-10-23T00:00:00Z"
_STORAGE = RuntimeStorageView(
    state_bytes=StoreBytesView(bytes=0, sampled_at=_SAMPLED),
    cache_roots=(),
    shared_task_environment_bytes=StoreBytesView(bytes=0, sampled_at=_SAMPLED),
)
_STARTUP = RuntimeStartupView(duration_ns=0, phases=())


def _yesterday() -> float:
    now = datetime.datetime.now(datetime.UTC)
    return (now - datetime.timedelta(days=1)).timestamp()


def _an_hour_ago() -> float:
    now = datetime.datetime.now(datetime.UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return max(now.timestamp() - 3600.0, midnight.timestamp() + 1.0)


@pytest.mark.anyio
async def test_a_code_run_counts_on_the_day_it_settled(tmp_path: Path) -> None:
    context = await open_worked_context(tmp_path / "work.db")
    inference = await context.answers(await context.hears("job"))
    # The first ran and ended yesterday; the second began then and ended today.
    started = _yesterday()
    context.time = started
    await context.thinks_and_runs("early", inference, UsageMetrics())
    context.time = started
    await context.thinks_and_runs(
        "late", inference, UsageMetrics(), turn=1, ran=_an_hour_ago() - started - 1.5
    )

    view = await build_runtime_stats_view(
        Instance(context.store), _BOUNDARY, _STORAGE, _STARTUP
    )

    assert view.code_runs.total == 2
    assert view.code_runs.settled_today == 1
    assert view.code_runs.running == 0
    assert (view.contexts.total, view.contexts.open) == (1, 1)
    assert view.inferences.total == 1
    await context.close()


@pytest.mark.anyio
async def test_a_degraded_boundary_reports_why_it_degraded() -> None:
    runtime = Instance()
    degraded = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
        ),
        degradation=ProcessBoundaryDegradation(
            code=ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
            detail="bwrap is not installed",
        ),
    )

    view = await build_runtime_stats_view(
        runtime,
        degraded,
        _STORAGE,
        _STARTUP,
    )

    assert view.process_boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert (
        view.process_boundary.degradation_code
        is ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND
    )
    assert view.process_boundary.degradation_detail == "bwrap is not installed"


@pytest.mark.anyio
async def test_strict_boundary_projects_strict_file_enforcement() -> None:
    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.BWRAP,
        guarantees=(
            ProcessBoundaryGuarantee.PID_NAMESPACE,
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
        ),
    )

    view = await build_runtime_stats_view(
        Instance(),
        boundary,
        _STORAGE,
        _STARTUP,
    )

    assert view.process_boundary.file_enforcement is FileEnforcementStrength.STRICT


def _managed_degraded_boundary() -> ResolvedProcessBoundary:
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
        ),
        degradation=ProcessBoundaryDegradation(
            code=ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
            detail="bwrap is not available on PATH",
        ),
    )


@pytest.mark.anyio
async def test_managed_process_projects_degraded_python_only() -> None:
    view = await build_runtime_stats_view(
        Instance(),
        _managed_degraded_boundary(),
        _STORAGE,
        _STARTUP,
    )

    assert (
        view.process_boundary.file_enforcement
        is FileEnforcementStrength.DEGRADED_PYTHON_ONLY
    )
    assert view.process_boundary.degradation_detail == "bwrap is not available on PATH"


@pytest.mark.anyio
async def test_an_empty_instance_reports_zero_rather_than_failing() -> None:
    view = await build_runtime_stats_view(
        Instance(),
        _BOUNDARY,
        _STORAGE,
        _STARTUP,
    )

    assert view.contexts.total == 0
    assert view.inferences.total == 0
    assert view.code_runs.total == 0


@pytest.mark.anyio
async def test_the_host_process_is_read_live() -> None:
    view = await build_runtime_stats_view(
        Instance(),
        _BOUNDARY,
        _STORAGE,
        _STARTUP,
    )

    assert view.process.pid > 0
    assert view.process.rss_bytes > 0
    assert view.process.system_total_bytes > 0
    assert view.uptime_seconds >= 0.0


@pytest.mark.anyio
async def test_linux_without_bwrap_projects_managed_python_confinement() -> None:
    """Linux without bwrap stays a managed process under python confinement.

    Isolation stays in force. The withdrawn auto mode is not a user mode.
    """

    boundary = ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.MANAGED_PROCESS,
        isolation_released=False,
        mode=SandboxMode.WORKSPACE_WRITE,
        guarantees=(
            ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
            ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
        ),
        degradation=ProcessBoundaryDegradation(
            code=ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
            detail="bwrap is not installed",
        ),
    )
    view = await build_runtime_stats_view(Instance(), boundary, _STORAGE, _STARTUP)
    assert view.process_boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    assert view.process_boundary.isolation_released is False
    assert view.process_boundary.mode is SandboxMode.WORKSPACE_WRITE
    assert (
        view.process_boundary.file_enforcement
        is FileEnforcementStrength.DEGRADED_PYTHON_ONLY
    )
    assert (
        view.process_boundary.degradation_code
        is ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND
    )


@pytest.mark.anyio
async def test_runtime_stats_project_the_in_memory_startup_snapshot() -> None:
    recorded = RuntimeStartupView(
        duration_ns=40,
        phases=(
            RuntimeStartupPhaseView(
                name=RuntimeStartupPhaseName.CONFIG_LOAD,
                duration_ns=10,
                start_ns=100,
                end_ns=110,
            ),
            RuntimeStartupPhaseView(
                name=RuntimeStartupPhaseName.STORE_OPEN,
                duration_ns=30,
                start_ns=110,
                end_ns=140,
            ),
        ),
    )
    view = await build_runtime_stats_view(
        Instance(),
        _BOUNDARY,
        _STORAGE,
        recorded,
    )
    assert view.startup == recorded
