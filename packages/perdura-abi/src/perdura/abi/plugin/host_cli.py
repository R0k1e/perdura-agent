"""Host CLI process ports exposed to Plugin adapters."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from typing import Protocol

from perdura.abi.plugin.permission import ExecutionEnvironmentPermissionObject
from perdura.primitive.identities import ContextId, InstanceId


class HostCliStdinPort(Protocol):
    """The writable half of a broker-managed Host CLI stdin pipe."""

    def write(self, data: bytes) -> None: ...

    async def drain(self) -> None: ...


class HostCliStdoutPort(Protocol):
    """The readable half of a broker-managed Host CLI stdout pipe."""

    async def read(self, n: int) -> bytes: ...

    async def readline(self) -> bytes: ...


class HostCliProcessPort(Protocol):
    """Lifecycle and stdio surface required by one protocol adapter."""

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stdin(self) -> HostCliStdinPort | None: ...

    @property
    def stdout(self) -> HostCliStdoutPort | None: ...

    async def terminate(self, *, grace_s: float = 5.0) -> int | None: ...

    async def hard_kill(self, *, wait_timeout: float = 5.0) -> int | None: ...

    async def communicate(
        self,
        input_data: bytes | None = None,
        *,
        timeout: float | None = None,
        on_stdout: Callable[[bytes], None] | None = None,
        on_stderr: Callable[[bytes], None] | None = None,
    ) -> HostCliProcessOutputPort:
        """Feed stdin, read both streams to their end, and wait for the exit.

        ``on_stdout`` and ``on_stderr`` are called with each chunk as it is
        read, so a caller can show output while the process is still running.
        The returned output is the whole of both streams either way.
        """
        ...


class HostCliProcessOutputPort(Protocol):
    @property
    def stdout(self) -> bytes: ...

    @property
    def stderr(self) -> bytes: ...

    @property
    def returncode(self) -> int | None: ...


class HostCliExecutorPort(Protocol):
    """One Host-owned entry point for arbitrary executable names."""

    def require_non_root_principal(self) -> None: ...

    def execution_environment(
        self, *, instance_id: InstanceId, context_id: ContextId
    ) -> ExecutionEnvironmentPermissionObject: ...

    def resolve(self, executable: str) -> str: ...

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
    ) -> HostCliProcessPort: ...


__all__ = [
    "HostCliExecutorPort",
    "HostCliProcessOutputPort",
    "HostCliProcessPort",
    "HostCliStdinPort",
    "HostCliStdoutPort",
]
