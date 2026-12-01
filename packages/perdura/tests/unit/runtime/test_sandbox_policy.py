from pathlib import Path

import pytest
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryDegradationCode,
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)


def _capability_boundary() -> ResolvedProcessBoundary:
    return ResolvedProcessBoundary(
        kind=ProcessBoundaryKind.BWRAP,
        executable=Path("/usr/bin/bwrap"),
        guarantees=(
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
            ProcessBoundaryGuarantee.NETWORK_ISOLATION,
        ),
    )


@pytest.mark.parametrize("mode", (SandboxMode.READ_ONLY, SandboxMode.WORKSPACE_WRITE))
def test_a_confined_mode_keeps_the_probed_boundary(mode: SandboxMode) -> None:
    """read-only and workspace-write use the Host probe.

    A user-facing managed_process mode no longer exists, so nothing forces
    the managed boundary while a probed OS sandbox is present.
    """

    boundary = resolve_boundary_for_mode(_capability_boundary(), mode)

    assert boundary.kind is ProcessBoundaryKind.BWRAP
    assert boundary.executable == Path("/usr/bin/bwrap")
    assert boundary.mode is mode
    assert not boundary.isolation_released
    assert ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION in boundary.guarantees
    assert ProcessBoundaryGuarantee.NETWORK_ISOLATION in boundary.guarantees


def test_full_access_releases_isolation_even_when_a_sandbox_was_probed() -> None:
    capability = _capability_boundary()

    from_capability = resolve_boundary_for_mode(capability, SandboxMode.FULL_ACCESS)
    without_probe = resolve_boundary_for_mode(None, SandboxMode.FULL_ACCESS)

    for boundary in (from_capability, without_probe):
        assert boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
        assert boundary.executable is None
        assert boundary.mode is SandboxMode.FULL_ACCESS
        assert boundary.isolation_released
        assert ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION not in boundary.guarantees
        assert ProcessBoundaryGuarantee.NETWORK_ISOLATION not in boundary.guarantees
        assert ProcessBoundaryGuarantee.PYTHON_CONFINEMENT not in boundary.guarantees
        assert ProcessBoundaryGuarantee.PROCESS_LIFECYCLE in boundary.guarantees
        assert ProcessBoundaryGuarantee.RESOURCE_LIMITS in boundary.guarantees
        assert ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT in boundary.guarantees
        assert boundary.degradation is not None
        assert boundary.degradation.code is ProcessBoundaryDegradationCode.UNSANDBOXED
        assert boundary.degradation.detail == "full-access runs with no OS sandbox"


def test_every_sandbox_mode_states_whether_it_releases_isolation() -> None:
    """One predicate answers for the whole enum, and boundary resolution agrees."""

    answers = {mode: mode.releases_isolation for mode in SandboxMode}

    assert answers == {
        SandboxMode.READ_ONLY: False,
        SandboxMode.WORKSPACE_WRITE: False,
        SandboxMode.FULL_ACCESS: True,
    }
    for mode in answers:
        boundary = resolve_boundary_for_mode(_capability_boundary(), mode)
        assert boundary.mode is mode
        holds_filesystem_isolation = (
            ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION in boundary.guarantees
        )
        assert holds_filesystem_isolation is (mode is not SandboxMode.FULL_ACCESS)


def test_a_confined_mode_requires_the_host_capability_probe() -> None:
    for mode in (SandboxMode.READ_ONLY, SandboxMode.WORKSPACE_WRITE):
        with pytest.raises(ValueError, match="capability probe"):
            resolve_boundary_for_mode(None, mode)
