"""Behavior of the runtime stats the observability page reads."""

from __future__ import annotations

import datetime

import pytest
from helpers.conversation_state import conversation_of
from helpers.long_context_history import long_context
from perdura.abi.execution.process_boundary import (
    FileEnforcementStrength,
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.syscall import (
    OperationOutcome,
    OperationPhase,
    StepOperationOrigin,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.observability import (
    RuntimeStartupPhaseName,
    RuntimeStartupPhaseView,
    RuntimeStartupView,
    RuntimeStorageView,
    StoreBytesView,
)
from perdura.infra.diagnostics.runtime_stats import build_runtime_stats_view
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.models import (
    AttemptOrdinal,
    StepOutput,
    StepTerminal,
    StepTerminalKind,
)
from perdura.kernel.operation.records import NativeOperationRecord, NativeOperationState
from perdura.kernel.run.projections import StepProjection
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)

_CONTEXT_ID = ContextId("long-context")
_RUN_ID = RunId("run-0")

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

_BASE = long_context(runs=1, steps_per_run=1, messages_per_run=0).state


def _context_state(
    *,
    steps: tuple[StepProjection, ...],
    operations: NativeOperationState,
) -> ContextState:
    return ContextState(
        record=_BASE.record,
        communication=_BASE.communication,
        runs=(
            _BASE.runs[0].model_copy(
                update={"step_ids": tuple(step.step_id for step in steps)}
            ),
        ),
        steps=steps,
        conversation=conversation_of(steps),
        operations=operations,
    )


class _Runtime:
    def __init__(self, states: dict[ContextId, ContextState]) -> None:
        self._states = states

    def context_ids(self) -> tuple[ContextId, ...]:
        return tuple(self._states)

    async def current(self, context_id: ContextId) -> ContextState:
        return (await self.snapshot(context_id)).current_view()

    async def snapshot(self, context_id: ContextId) -> ContextState:
        return self._states[context_id]


def _step(index: int, *, at: float) -> StepProjection:
    return StepProjection(
        step_id=StepId(f"step-{index}"),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        seq=StepSeq(index),
        attempt=AttemptOrdinal(1),
        started_message_id=MessageId(f"step-{index}-started"),
        started_at=OccurredAt(at),
        inbox_message_ids=(),
        terminal=StepTerminal(
            kind=StepTerminalKind.COMPLETED, output=StepOutput(value=None), error=None
        ),
        terminal_message_id=MessageId(f"step-{index}:completed"),
        terminal_at=OccurredAt(1.0),
    )


def _operation(index: int, *, terminal_at: float) -> NativeOperationRecord:
    return NativeOperationRecord(
        host_handle_source_operation_id=None,
        operation_id=OperationId(f"op-{index}"),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        origin=StepOperationOrigin(step_id=StepId(f"step-{index}")),
        request=SyscallRequest(
            name="fs.read", result_authority=MessageAuthority.RUNTIME, arguments={}
        ),
        request_message_id=MessageId(f"op-{index}-requested"),
        deadline_at=OccurredAt(terminal_at + 30.0),
        requested_at=OccurredAt(terminal_at - 1.0),
        phase=OperationPhase.SETTLED,
        outcome=OperationOutcome.SUCCEEDED,
        terminal_message_id=MessageId(f"op-{index}-succeeded"),
        terminal_at=OccurredAt(terminal_at),
        result=SyscallResult(value=None),
    )


def _yesterday() -> float:
    now = datetime.datetime.now(datetime.UTC)
    return (now - datetime.timedelta(days=1)).timestamp()


def _an_hour_ago() -> float:
    now = datetime.datetime.now(datetime.UTC)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return max(now.timestamp() - 3600.0, midnight.timestamp() + 1.0)


@pytest.mark.anyio
async def test_steps_are_counted_as_active_today_by_their_syscall_clocks() -> None:
    """A Step's lifecycle clock dates its cause, so only syscalls can bucket it."""
    state = _context_state(
        steps=(
            # Both Steps carry a stale lifecycle clock: the Message that
            # enabled them is old, even though one ran its work today.
            _step(0, at=_yesterday()),
            _step(1, at=_yesterday()),
        ),
        operations=NativeOperationState(
            operations=(
                _operation(0, terminal_at=_yesterday()),
                _operation(1, terminal_at=_an_hour_ago()),
            )
        ),
    )
    runtime = _Runtime({ContextId("long-context"): state})

    view = await build_runtime_stats_view(
        runtime,
        _BOUNDARY,
        _STORAGE,
        _STARTUP,
    )

    assert view.steps.total == 2
    assert view.steps.active_today == 1


@pytest.mark.anyio
async def test_a_degraded_boundary_reports_why_it_degraded() -> None:
    runtime = _Runtime({})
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
        _Runtime({}),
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
        _Runtime({}),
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
        _Runtime({}),
        _BOUNDARY,
        _STORAGE,
        _STARTUP,
    )

    assert view.contexts.total == 0
    assert view.runs.total == 0
    assert view.steps.total == 0


@pytest.mark.anyio
async def test_the_host_process_is_read_live() -> None:
    view = await build_runtime_stats_view(
        _Runtime({}),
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
    view = await build_runtime_stats_view(_Runtime({}), boundary, _STORAGE, _STARTUP)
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
        _Runtime({}),
        _BOUNDARY,
        _STORAGE,
        recorded,
    )
    assert view.startup == recorded
