"""Resolved process boundary exposed to subprocess-launching plugins."""

from enum import StrEnum
from pathlib import Path

from pydantic import BaseModel, ConfigDict


class ProcessBoundaryKind(StrEnum):
    BWRAP = "bwrap"
    SEATBELT = "seatbelt"
    MANAGED_PROCESS = "managed_process"


class SandboxMode(StrEnum):
    """The filesystem boundary of a run.

    ``read-only`` and ``workspace-write`` read any file except protected paths.
    ``read-only`` writes the agentdir and temporary directory. ``workspace-write``
    also writes the workspace and the Personal directory. ``full-access`` runs
    with no sandbox. An operating-system sandbox that cannot be built is not a
    mode: the run warns and continues, and these write-scope checks remain.
    """

    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"
    FULL_ACCESS = "full-access"

    @property
    def releases_isolation(self) -> bool:
        """Whether this mode runs with no platform sandbox and no inner file patches."""

        return self is SandboxMode.FULL_ACCESS


class ProcessBoundaryGuarantee(StrEnum):
    PROCESS_LIFECYCLE = "process_lifecycle"
    PYTHON_CONFINEMENT = "python_confinement"
    RESOURCE_LIMITS = "resource_limits"
    ZMQ_HANDSHAKE_TIMEOUT = "zmq_handshake_timeout"
    FILESYSTEM_ISOLATION = "filesystem_isolation"
    PRIVATE_TMP = "private_tmp"
    USER_NAMESPACE = "user_namespace"
    PID_NAMESPACE = "pid_namespace"
    IPC_NAMESPACE = "ipc_namespace"
    NETWORK_ISOLATION = "network_isolation"
    SYSCALL_RESTRICTIONS = "syscall_restrictions"
    NO_NEW_PRIVILEGES = "no_new_privileges"
    CAPABILITY_DROP = "capability_drop"
    NATIVE_SECCOMP = "native_seccomp"
    # Proven only when the platform can compose a read-only Host home lower with
    # an isolated writable upper. A platform that cannot prove it does not
    # advertise the Host-CLI profile at all.
    COPY_ON_WRITE_HOME = "copy_on_write_home"
    # Proven only when the platform can hold a private network namespace whose
    # every TCP connect is redirected to a Task-owned gateway with no external
    # route of its own.
    TRANSPARENT_NETWORK_GATEWAY = "transparent_network_gateway"
    # Proven only when the Task network environment is not the Host's: a Task
    # addressing its own loopback cannot reach a service the Host runs on
    # loopback. Strictly stronger than NETWORK_ISOLATION, which states only that
    # no external route exists; a platform can prove that one and not this one,
    # and the absence is reported rather than described as isolation.
    ISOLATED_TASK_NETWORK = "isolated_task_network"


class LandlockApplicationOutcome(StrEnum):
    """Boot-handshake report of one sandbox subprocess's Landlock outcome.

    Live sandboxes never attempt a ruleset and report ``NOT_APPLICABLE``.
    ``APPLIED`` and ``FAILED`` remain so the Host can decode boot-state from
    older builds that still applied Landlock ABI 1. ``UNKNOWN`` is a missing
    field from an older build or a process that crashed before handshake.
    This value is diagnostic; it does not upgrade file-enforcement strength.
    """

    APPLIED = "applied"
    FAILED = "failed"
    NOT_APPLICABLE = "not_applicable"
    UNKNOWN = "unknown"


class FileEnforcementStrength(StrEnum):
    """The Dashboard-visible reading of how strongly a boundary confines files.

    Three levels: kernel-enforced, Python-interpreter patches only, or
    unconfined when the resolved realization releases those patches. A member never names a
    mechanism (STRICT already covers both bwrap and Seatbelt without naming
    either); the mechanism that produced a given reading is carried
    separately, in `ResolvedProcessBoundary.degradation.detail`.

    - STRICT: kernel-enforced with no known gap (bwrap or Seatbelt).
    - DEGRADED_PYTHON_ONLY: no kernel enforcement at all -- Python-interpreter
      patches only, which C extensions, subprocesses, and ctypes escape by
      construction. Linux managed degraded reads this tier: it does not apply
      Landlock.
    - UNCONFINED: neither OS file isolation nor Python path confinement.
    """

    STRICT = "strict"
    DEGRADED_PYTHON_ONLY = "degraded_python_only"
    UNCONFINED = "unconfined"


class ProcessBoundaryDegradationCode(StrEnum):
    CONSTRUCTOR_NOT_PREPARED = "constructor_not_prepared"
    USERNS_RESTRICTED_WITHOUT_PROFILE = "userns_restricted_without_profile"
    HOME_PROBE_FAILED = "home_probe_failed"
    GATEWAY_PROBE_FAILED = "gateway_probe_failed"
    RESTART_REQUIRED = "restart_required"
    BWRAP_NOT_FOUND = "bwrap_not_found"
    PROBE_FAILED = "probe_failed"
    PROBE_TIMEOUT = "probe_timeout"
    EXECUTION_DENIED = "execution_denied"
    SEATBELT_NOT_FOUND = "seatbelt_not_found"
    SEATBELT_PROBE_FAILED = "seatbelt_probe_failed"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    FORCED_MANAGED_PROCESS = "forced_managed_process"
    DANGEROUS_SKIP = "dangerous_skip"
    UNSANDBOXED = "unsandboxed"


class ProcessBoundaryDegradation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: ProcessBoundaryDegradationCode
    detail: str


class ResolvedProcessBoundary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ProcessBoundaryKind
    mode: SandboxMode = SandboxMode.WORKSPACE_WRITE
    isolation_released: bool = False
    executable: Path | None = None
    guarantees: tuple[ProcessBoundaryGuarantee, ...]
    degradation: ProcessBoundaryDegradation | None = None

    def describe(self) -> str:
        if self.degradation is None:
            return self.kind.value
        return f"{self.kind.value} (degraded: {self.degradation.code.value})"

    @property
    def isolates_the_task_network(self) -> bool:
        """Whether this boundary proved the Task network is not the Host's.

        The sole authority for that reading: every site that has to know whether
        a Host-side connection to a loopback address would reach the Task or the
        Host asks the resolved boundary instead of naming a platform.
        """

        return ProcessBoundaryGuarantee.ISOLATED_TASK_NETWORK in self.guarantees


def resolve_run_file_enforcement_strength(
    guarantees: tuple[ProcessBoundaryGuarantee, ...],
) -> FileEnforcementStrength:
    """The sole authority for how strongly one Task's file confinement holds.

    - `FILESYSTEM_ISOLATION` (bwrap/Seatbelt) reads as STRICT.
    - `PYTHON_CONFINEMENT` without filesystem isolation reads as
      `DEGRADED_PYTHON_ONLY`. Managed degraded does not apply Landlock.
    - A realization that carries neither is `UNCONFINED`.

    No case falls through to a value this function does not name.
    """

    if ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION in guarantees:
        return FileEnforcementStrength.STRICT
    if ProcessBoundaryGuarantee.PYTHON_CONFINEMENT in guarantees:
        return FileEnforcementStrength.DEGRADED_PYTHON_ONLY
    return FileEnforcementStrength.UNCONFINED


__all__ = [
    "FileEnforcementStrength",
    "LandlockApplicationOutcome",
    "ProcessBoundaryDegradation",
    "ProcessBoundaryDegradationCode",
    "ProcessBoundaryGuarantee",
    "ProcessBoundaryKind",
    "ResolvedProcessBoundary",
    "SandboxMode",
    "resolve_run_file_enforcement_strength",
]
