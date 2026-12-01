"""The single Host executable and process authority for connector CLIs.

Shell owns the persistent command-session surface.  Protocol connectors such
as Codex need a one-shot stdio process instead, but they must use the same Host
snapshot, executable resolution, environment policy, broker, and lifecycle
authority.  This module is the small common entry point for that second shape;
it deliberately contains no vendor-specific executable names.
"""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Mapping
from pathlib import Path

from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
    compose_task_process_environment,
)
from perdura.abi.plugin.permission import (
    ExecutionEnvironmentBoundary,
    ExecutionEnvironmentPermissionObject,
)
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.process.protocol import ManagedProcessKind
from perdura.primitive.identities import ContextId, InstanceId


class HostCliExecutableUnavailable(RuntimeError):
    """Raised when a Host CLI cannot be resolved from the startup Host PATH."""


class HostCliExecutor:
    """Resolve and launch arbitrary Host executables through one authority."""

    def __init__(
        self,
        *,
        host_environment: HostExecutionSnapshot,
        host_execution: HostExecutionPolicy,
        process_registry: ProcessRegistry,
    ) -> None:
        self._host_environment = host_environment
        self._host_execution = host_execution
        self._process_registry = process_registry
        self._host_euid = os.geteuid() if os.name == "posix" else None

    def execution_environment(
        self, *, instance_id: InstanceId, context_id: ContextId
    ) -> ExecutionEnvironmentPermissionObject:
        self._require_principal()
        return ExecutionEnvironmentPermissionObject(
            instance_id=instance_id,
            context_id=context_id,
            boundary=ExecutionEnvironmentBoundary.HOST,
            principal_identity=f"posix-euid:{self._host_euid}",
        )

    def _require_principal(self) -> None:
        if self._host_euid is None:
            raise HostCliExecutableUnavailable(
                "Host execution principal metadata is unavailable on this platform"
            )
        if os.geteuid() != self._host_euid:
            raise HostCliExecutableUnavailable(
                "Host execution principal changed after startup"
            )

    def require_non_root_principal(self) -> None:
        """Enforce a connector's explicit non-root principal requirement."""
        self._require_principal()
        if self._host_euid == 0:
            raise HostCliExecutableUnavailable(
                "This Host connector requires a non-root principal"
            )

    @property
    def host_environment(self) -> HostExecutionSnapshot:
        """Return the immutable Host snapshot used by every launch."""

        return self._host_environment

    @property
    def host_execution(self) -> HostExecutionPolicy:
        """Return the resolved restart-required Host execution policy."""

        return self._host_execution

    def environment(
        self,
        *,
        invocation: Mapping[str, str] | None = None,
    ) -> dict[str, str]:
        """Build one connector environment without consulting live ``os.environ``."""

        return compose_task_process_environment(
            snapshot=self._host_environment,
            policy=self._host_execution,
            invocation=invocation,
            runtime={},
        )

    def resolve(self, executable: str) -> str:
        """Resolve a logical or absolute executable against the startup PATH."""

        normalized = executable.strip()
        if not normalized:
            raise ValueError("HostCliExecutor.resolve executable must be non-empty")
        if Path(normalized).is_absolute():
            candidate = Path(normalized)
            if not candidate.is_file() or not candidate.stat().st_mode & 0o111:
                raise HostCliExecutableUnavailable(
                    "Host CLI executable is not an executable file; "
                    f"path={normalized!r}"
                )
            return str(candidate)

        path = self.environment().get("PATH", "")
        resolved = shutil.which(normalized, path=path)
        if resolved is None:
            raise HostCliExecutableUnavailable(
                "Host CLI executable was not found on the startup Host PATH; "
                f"executable={normalized!r}"
            )
        return str(Path(resolved).resolve())

    async def spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        cwd: str | None = None,
        invocation: Mapping[str, str] | None = None,
        stdin: int | None = asyncio.subprocess.PIPE,
        stdout: int | None = asyncio.subprocess.PIPE,
        stderr: int | None = asyncio.subprocess.DEVNULL,
        new_session: bool = True,
    ) -> ManagedProcess:
        """Spawn one Host CLI process through the resident process broker."""

        if not argv:
            raise ValueError("HostCliExecutor.spawn argv must be non-empty")
        self._require_principal()
        resolved_argv = (self.resolve(str(argv[0])), *(str(item) for item in argv[1:]))
        return await ManagedProcess.spawn(
            resolved_argv,
            kind=ManagedProcessKind.CONNECTOR,
            cwd=cwd,
            env=self.environment(invocation=invocation),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            new_session=new_session,
            registry=self._process_registry,
        )


__all__ = ["HostCliExecutableUnavailable", "HostCliExecutor"]
