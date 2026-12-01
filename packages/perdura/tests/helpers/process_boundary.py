"""Two resolved process boundaries, told apart by the Task network guarantee.

A test that asks what an Agent is told about a refused socket needs a boundary
that either proves the Task network environment is its own or does not. These
are the two answers, spelled once so no test invents a third.
"""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)

_COMMON_GUARANTEES = (
    ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
    ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
    ProcessBoundaryGuarantee.RESOURCE_LIMITS,
    ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
    ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
    ProcessBoundaryGuarantee.SYSCALL_RESTRICTIONS,
    ProcessBoundaryGuarantee.NETWORK_ISOLATION,
)

ISOLATED_TASK_NETWORK_BOUNDARY = ResolvedProcessBoundary(
    kind=ProcessBoundaryKind.BWRAP,
    executable=Path("/usr/bin/bwrap"),
    guarantees=(
        *_COMMON_GUARANTEES,
        ProcessBoundaryGuarantee.PRIVATE_TMP,
        ProcessBoundaryGuarantee.USER_NAMESPACE,
        ProcessBoundaryGuarantee.PID_NAMESPACE,
        ProcessBoundaryGuarantee.IPC_NAMESPACE,
        ProcessBoundaryGuarantee.NO_NEW_PRIVILEGES,
        ProcessBoundaryGuarantee.CAPABILITY_DROP,
        ProcessBoundaryGuarantee.NATIVE_SECCOMP,
        ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY,
        ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK,
    ),
)
"""A Host whose Task network environment is not its own."""

SHARED_LOOPBACK_BOUNDARY = ResolvedProcessBoundary(
    kind=ProcessBoundaryKind.SEATBELT,
    executable=Path("/usr/bin/sandbox-exec"),
    guarantees=_COMMON_GUARANTEES,
)
"""A Host that proves no external route and shares one loopback with the Task."""

__all__ = [
    "ISOLATED_TASK_NETWORK_BOUNDARY",
    "SHARED_LOOPBACK_BOUNDARY",
]
