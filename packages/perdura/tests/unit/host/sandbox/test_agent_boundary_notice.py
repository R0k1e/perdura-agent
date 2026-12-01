"""The Agent reads its execution boundary without mechanism names."""

from __future__ import annotations

import pytest
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.infra.runtime.sandbox.boundary_notice import (
    agent_boundary_notice,
    process_boundary_notice,
)

_SEATBELT = ResolvedProcessBoundary(
    kind=ProcessBoundaryKind.SEATBELT,
    guarantees=(
        ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
        ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
        ProcessBoundaryGuarantee.RESOURCE_LIMITS,
        ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
        ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
        ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
        ProcessBoundaryGuarantee.NETWORK_ISOLATION,
    ),
)
_MANAGED = ResolvedProcessBoundary(
    kind=ProcessBoundaryKind.MANAGED_PROCESS,
    guarantees=(ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,),
)
_RELEASED = ResolvedProcessBoundary(
    kind=ProcessBoundaryKind.MANAGED_PROCESS,
    isolation_released=True,
    guarantees=(),
)


@pytest.mark.parametrize("boundary", [_SEATBELT, _MANAGED, _RELEASED])
def test_the_agent_notice_names_no_mechanism(
    boundary: ResolvedProcessBoundary,
) -> None:
    notice = agent_boundary_notice(boundary)

    assert boundary.kind.value not in notice
    for guarantee in ProcessBoundaryGuarantee:
        assert guarantee.value not in notice


@pytest.mark.parametrize("boundary", [_SEATBELT, _MANAGED, _RELEASED])
def test_the_agent_notice_keeps_every_residual_gap_the_operator_reads(
    boundary: ResolvedProcessBoundary,
) -> None:
    operator_lines = process_boundary_notice(boundary).splitlines()[2:]
    agent = agent_boundary_notice(boundary)

    for line in operator_lines:
        if "loopback" in line:
            assert "loopback" in agent
        else:
            assert line in agent.splitlines()
