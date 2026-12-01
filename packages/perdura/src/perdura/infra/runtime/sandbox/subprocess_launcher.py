from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from perdura.abi.execution.process_boundary import (
    ProcessBoundaryGuarantee,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import ProcessMode, SandboxProfile
from perdura.infra.runtime.sandbox.filesystem_bind_plan import (
    NativeFilesystemBinding,
    NativeFilesystemDenialMask,
)
from perdura.infra.runtime.sandbox.isolation import (
    IsolationRequest,
    select_isolation_backend,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential


class SandboxSubprocessKind(StrEnum):
    BOOTSTRAP = "bootstrap"
    SHELL = "shell"
    SHELL_ONE_SHOT = "shell_one_shot"
    COMPUTE = "compute"


def build_isolated_subprocess_cmd(
    *,
    kind: SandboxSubprocessKind,
    base_cmd: tuple[str, ...],
    workdir: Path,
    runtime_identity: str,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile | None,
    extra_ro_paths: tuple[str, ...] = (),
    ipc_socket_paths: tuple[str, ...] = (),
    chdir: Path | None = None,
    joined_network_namespace: bool = False,
    resolver_file: Path | None = None,
    credential: NamespaceCredential = NamespaceCredential.ORDINARY,
    file_bindings: tuple[NativeFilesystemBinding, ...] = (),
    file_denial_masks: tuple[NativeFilesystemDenialMask, ...] = (),
    cwd_descriptor: int | None = None,
    http_egress_proxy_port: int | None = None,
) -> list[str]:
    _require_subprocess_authority(kind=kind, sandbox_profile=sandbox_profile)
    backend = select_isolation_backend(process_boundary)
    request = IsolationRequest(
        base_cmd=base_cmd,
        workdir=workdir,
        runtime_identity=runtime_identity,
        extra_ro_paths=extra_ro_paths,
        ipc_socket_paths=ipc_socket_paths,
        sandbox_profile=sandbox_profile,
        file_bindings=file_bindings,
        file_denial_masks=file_denial_masks,
        cwd_descriptor=cwd_descriptor,
        chdir=chdir,
        task_network_environment=_runs_in_the_task_network_environment(kind),
        http_egress_proxy_port=http_egress_proxy_port,
        joined_network_namespace=joined_network_namespace,
        resolver_file=resolver_file,
        credential=credential,
        native_hardening=kind
        in {SandboxSubprocessKind.SHELL, SandboxSubprocessKind.SHELL_ONE_SHOT},
        required_guarantees=_required_guarantees(
            kind,
            process_boundary=process_boundary,
            sandbox_profile=sandbox_profile,
            joined_network_namespace=joined_network_namespace,
        ),
    )
    return list(backend.isolate(request))


def _runs_in_the_task_network_environment(kind: SandboxSubprocessKind) -> bool:
    """Whether this kind of process is admitted into the Task's own network.

    A Task's commands are: they start services and reach them. The Task Python
    process is not: it reaches the network only through the typed boundary, and
    a raw socket of its own stays refused on every platform. The sole authority
    for that distinction — a backend asks the request, not the kind.
    """

    return kind is not SandboxSubprocessKind.BOOTSTRAP


def _required_guarantees(
    kind: SandboxSubprocessKind,
    *,
    process_boundary: ResolvedProcessBoundary,
    sandbox_profile: SandboxProfile | None,
    joined_network_namespace: bool,
) -> tuple[ProcessBoundaryGuarantee, ...]:
    """Guarantees this spawn needs from the resolved boundary.

    full-access and a managed process have no OS sandbox, so they demand
    none. A confined command needs a filesystem boundary. It needs network
    isolation only when the profile denies network; a profile that does not
    set ``network`` still denies it. Bootstrap stays on the gateway fact
    alone: its process mode is not the Task's.
    """

    if (
        process_boundary.isolation_released
        or process_boundary.kind is ProcessBoundaryKind.MANAGED_PROCESS
    ):
        return ()
    gateway = (
        (ProcessBoundaryGuarantee.TRANSPARENT_NETWORK_GATEWAY,)
        if joined_network_namespace
        else ()
    )
    if kind is SandboxSubprocessKind.BOOTSTRAP:
        return gateway
    network = (
        (ProcessBoundaryGuarantee.NETWORK_ISOLATION,)
        if sandbox_profile is not None and not sandbox_profile.network
        else ()
    )
    return (
        ProcessBoundaryGuarantee.FILESYSTEM_ISOLATION,
        *network,
        *gateway,
    )


class ProcessSpawnDenied(PermissionError):
    """This Task's boundary does not let it start a process.

    Expected: the Agent is told no process can start here and what to do,
    because no retry or approval changes the boundary.
    """

    @property
    def agent_sentence(self) -> str:
        return (
            "This Task may not start a process (its sandbox profile does not "
            "allow PROCESS), so nothing ran. Do the work without a shell, or "
            "tell the user it needs one."
        )


def _require_subprocess_authority(
    *,
    kind: SandboxSubprocessKind,
    sandbox_profile: SandboxProfile | None,
) -> None:
    if kind is SandboxSubprocessKind.BOOTSTRAP:
        return
    if sandbox_profile is None:
        raise ProcessSpawnDenied(
            f"AccessDenied: PROCESS 'spawn' denied target={kind.value!r}"
        )
    if sandbox_profile.process_mode is not ProcessMode.ALLOW:
        raise ProcessSpawnDenied(
            "AccessDenied: PROCESS 'spawn' denied "
            f"target={kind.value!r} profile_id={sandbox_profile.profile_id!r} "
            f"process_mode={sandbox_profile.process_mode.value!r}"
        )


__all__ = [
    "ProcessSpawnDenied",
    "SandboxSubprocessKind",
    "build_isolated_subprocess_cmd",
]
