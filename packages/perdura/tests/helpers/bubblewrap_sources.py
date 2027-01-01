"""Record which sources bubblewrap would require at each real launch.

Bubblewrap refuses to start at the first missing source of a plain bind, and
only Linux runs it. The launches themselves are the same on every platform, so
rendering the bubblewrap command from the request of each one names a missing
source wherever the test runs. The private home and temporary directory that
bubblewrap's constructor adds are not part of a request made elsewhere, and
the Host creates the shared memory directory of a process only on Linux.
"""

import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.infra.runtime.sandbox import subprocess_launcher
from perdura.infra.runtime.sandbox.isolation import (
    IsolationBackend,
    IsolationRequest,
    build_bwrap_cmd,
    select_isolation_backend,
)
from perdura.infra.runtime.sandbox.task_namespace_launch import SHARED_MEMORY_DIRECTORY

_REQUIRED_BINDS = frozenset({"--bind", "--ro-bind", "--dev-bind"})


def required_bind_sources(command: Sequence[str]) -> tuple[Path, ...]:
    """The path sources that must exist; `-try` and descriptor binds need none."""
    options = command[: command.index("--")]
    return tuple(
        Path(options[index + 1])
        for index, option in enumerate(options)
        if option in _REQUIRED_BINDS
    )


@dataclass(frozen=True)
class LaunchSources:
    """One launch: whether it is a command, and what bubblewrap would require."""

    shell_command: bool
    required: tuple[Path, ...]
    missing: tuple[Path, ...]


@dataclass
class RecordedLaunches:
    launches: list[LaunchSources] = field(default_factory=list)

    def record(self, request: IsolationRequest) -> None:
        required = required_bind_sources(
            build_bwrap_cmd(
                list(request.base_cmd),
                request.workdir,
                extra_ro_paths=list(request.extra_ro_paths),
                ipc_socket_paths=list(request.ipc_socket_paths),
                sandbox_profile=request.sandbox_profile,
                chdir=request.chdir,
                joined_network_namespace=request.joined_network_namespace,
                resolver_file=request.resolver_file,
                credential=request.credential,
                native_hardening=request.native_hardening,
                file_bindings=request.file_bindings,
                file_denial_masks=request.file_denial_masks,
                cwd_descriptor=request.cwd_descriptor,
            )
        )
        self.launches.append(
            LaunchSources(
                shell_command=request.native_hardening,
                required=required,
                missing=tuple(
                    path
                    for path in required
                    if not path.exists()
                    and (
                        sys.platform == "linux"
                        or not path.is_relative_to(SHARED_MEMORY_DIRECTORY)
                    )
                ),
            )
        )

    def require_every_source(self) -> None:
        for launch in self.launches:
            assert launch.required, "The profile of a launch binds its own directories"
            assert not launch.missing, (
                "bubblewrap would not start this process: "
                f"command={launch.shell_command} missing={launch.missing}"
            )


@dataclass(frozen=True)
class _RecordingBackend:
    backend: IsolationBackend
    recorded: RecordedLaunches

    def isolate(self, request: IsolationRequest) -> tuple[str, ...]:
        self.recorded.record(request)
        return self.backend.isolate(request)

    def describe(self) -> str:
        return self.backend.describe()


def record_launch_sources(monkeypatch: pytest.MonkeyPatch) -> RecordedLaunches:
    """Record every sandboxed launch from here to the end of the test."""
    recorded = RecordedLaunches()

    def select(boundary: ResolvedProcessBoundary) -> IsolationBackend:
        return _RecordingBackend(select_isolation_backend(boundary), recorded)

    monkeypatch.setattr(subprocess_launcher, "select_isolation_backend", select)
    return recorded
