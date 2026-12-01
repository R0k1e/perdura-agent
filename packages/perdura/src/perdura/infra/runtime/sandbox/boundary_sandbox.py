"""Unified boundary-sandbox abstraction.

A *boundary sandbox* runs a command in an isolated subprocess at the host
boundary (bwrap/seatbelt via ``build_isolated_subprocess_cmd``). It is the single
construction + lifecycle seam shared by the two boundary operations that spawn
isolated processes:

* **shell** — a long-lived sandbox: spawn → hold → tear down on close.
* **compute** — a one-shot sandbox: spawn → run → tear down.

This module does not change isolation or security behavior; it consolidates the
``build_isolated_subprocess_cmd`` invocation and names the two lifecycles so both
callers go through one honest abstraction instead of each assembling the launch
request independently.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.sandbox import SandboxProfile
from perdura.infra.runtime.sandbox.filesystem_bind_plan import (
    NativeFilesystemBinding,
    NativeFilesystemDenialMask,
)
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential
from pydantic import BaseModel, ConfigDict


class BoundarySandboxLifecycle(StrEnum):
    """How long a boundary sandbox lives relative to the resource it hosts."""

    ONE_SHOT = "one_shot"
    LONG_LIVED = "long_lived"


_KIND_LIFECYCLE: dict[SandboxSubprocessKind, BoundarySandboxLifecycle] = {
    SandboxSubprocessKind.SHELL: BoundarySandboxLifecycle.LONG_LIVED,
    SandboxSubprocessKind.SHELL_ONE_SHOT: BoundarySandboxLifecycle.ONE_SHOT,
    SandboxSubprocessKind.COMPUTE: BoundarySandboxLifecycle.ONE_SHOT,
    SandboxSubprocessKind.BOOTSTRAP: BoundarySandboxLifecycle.ONE_SHOT,
}


class BoundarySandbox(BaseModel):
    """An isolated boundary sandbox specification with a stated lifecycle.

    Holds the authoritative launch inputs and resolves the isolated argv through
    the single ``build_isolated_subprocess_cmd`` entry. The lifecycle is derived
    from ``kind`` so the one-shot vs long-lived contract is explicit and
    consistent across callers.
    """

    model_config = ConfigDict(frozen=True)

    kind: SandboxSubprocessKind
    base_cmd: tuple[str, ...]
    workdir: Path
    runtime_identity: str
    process_boundary: ResolvedProcessBoundary
    sandbox_profile: SandboxProfile
    extra_ro_paths: tuple[str, ...] = ()
    ipc_socket_paths: tuple[str, ...] = ()
    chdir: Path | None = None
    joined_network_namespace: bool = False
    resolver_file: Path | None = None
    credential: NamespaceCredential = NamespaceCredential.ORDINARY
    file_bindings: tuple[NativeFilesystemBinding, ...] = ()
    file_denial_masks: tuple[NativeFilesystemDenialMask, ...] = ()
    cwd_descriptor: int | None = None
    http_egress_proxy_port: int | None = None

    @property
    def lifecycle(self) -> BoundarySandboxLifecycle:
        return _KIND_LIFECYCLE[self.kind]

    def isolated_cmd(self) -> list[str]:
        """Resolve the fully isolated argv for this boundary sandbox."""
        return build_isolated_subprocess_cmd(
            kind=self.kind,
            base_cmd=self.base_cmd,
            workdir=self.workdir,
            runtime_identity=self.runtime_identity,
            process_boundary=self.process_boundary,
            sandbox_profile=self.sandbox_profile,
            extra_ro_paths=self.extra_ro_paths,
            ipc_socket_paths=self.ipc_socket_paths,
            chdir=self.chdir,
            joined_network_namespace=self.joined_network_namespace,
            resolver_file=self.resolver_file,
            credential=self.credential,
            file_bindings=self.file_bindings,
            file_denial_masks=self.file_denial_masks,
            cwd_descriptor=self.cwd_descriptor,
            http_egress_proxy_port=self.http_egress_proxy_port,
        )


__all__ = [
    "BoundarySandbox",
    "BoundarySandboxLifecycle",
]
