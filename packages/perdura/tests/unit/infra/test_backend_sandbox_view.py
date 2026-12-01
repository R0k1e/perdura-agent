from __future__ import annotations

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradation,
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.contracts.dashboard.instance_diagnostics import DashboardSandboxState
from perdura.infra.runtime.config.runtime_queries import sandbox_view


def test_an_unprepared_linux_host_reports_no_system_sandbox_with_the_preparation() -> (
    None
):
    view = sandbox_view(
        ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(),
            degradation=ProcessBoundaryDegradation(
                code=ProcessBoundaryDegradationCode.BWRAP_NOT_FOUND,
                detail="bwrap is not available on PATH",
            ),
        )
    )

    assert view.state is DashboardSandboxState.DEGRADED
    assert view.command == "./scripts/install.sh --prepare-system"
    assert view.requires_sudo


def test_a_refused_probe_reports_its_state_without_a_command_that_cannot_help() -> None:
    view = sandbox_view(
        ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.MANAGED_PROCESS,
            guarantees=(),
            degradation=ProcessBoundaryDegradation(
                code=ProcessBoundaryDegradationCode.EXECUTION_DENIED,
                detail="the kernel refused the namespace",
            ),
        )
    )

    assert view.state is DashboardSandboxState.DEGRADED
    assert view.command is None


def test_a_sandboxed_host_reports_available() -> None:
    view = sandbox_view(
        ResolvedProcessBoundary(
            kind=ProcessBoundaryKind.SEATBELT,
            guarantees=(
                ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
                ProcessBoundaryGuarantee.NETWORK_ISOLATION,
            ),
        )
    )

    assert view.state is DashboardSandboxState.AVAILABLE
    assert view.command is None
