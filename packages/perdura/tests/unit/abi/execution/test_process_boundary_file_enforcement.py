"""`resolve_run_file_enforcement_strength` is the sole, total reading of one
Task's file confinement.

Three levels, no fall-through: strict (`FILESYSTEM_ISOLATION`, bwrap/Seatbelt),
Python-only (`PYTHON_CONFINEMENT`) and unconfined (released guards).
Managed degraded does not apply Landlock, so no Task earns a kernel-enforced
degraded tier.
"""

from __future__ import annotations

from perdura.abi.execution.process_boundary import (
    FileEnforcementStrength,
    ProcessBoundaryGuarantee,
    resolve_run_file_enforcement_strength,
)


def test_file_enforcement_strength_has_no_kernel_enforced_tier() -> None:
    assert [member.value for member in FileEnforcementStrength] == [
        "strict",
        "degraded_python_only",
        "unconfined",
    ]


def test_filesystem_isolation_reads_strict() -> None:
    guarantees = (
        ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
        ProcessBoundaryGuarantee.PID_NAMESPACE,
    )

    assert (
        resolve_run_file_enforcement_strength(guarantees)
        is FileEnforcementStrength.STRICT
    )


def test_managed_process_reads_degraded_python_only() -> None:
    guarantees = (
        ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
        ProcessBoundaryGuarantee.PYTHON_CONFINEMENT,
        ProcessBoundaryGuarantee.RESOURCE_LIMITS,
        ProcessBoundaryGuarantee.ZMQ_HANDSHAKE_TIMEOUT,
    )
    assert (
        resolve_run_file_enforcement_strength(guarantees)
        is FileEnforcementStrength.DEGRADED_PYTHON_ONLY
    )


def test_released_python_confinement_reads_unconfined() -> None:
    guarantees = (
        ProcessBoundaryGuarantee.PROCESS_LIFECYCLE,
        ProcessBoundaryGuarantee.RESOURCE_LIMITS,
    )
    assert (
        resolve_run_file_enforcement_strength(guarantees)
        is FileEnforcementStrength.UNCONFINED
    )
