"""A released-isolation Task does not take a Host-CLI overlay."""

from __future__ import annotations

from pathlib import Path

from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    EnvironmentValue,
    HostExecutionPolicy,
    HostExecutionSnapshot,
    HostFilesystemMode,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxProcessHome,
    SandboxProfile,
)
from perdura.infra.runtime.sandbox.access_profile import runtime_process_home
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.isolation import (
    IsolationRequest,
    select_isolation_backend,
)
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_boundary_for_mode,
)

_RELEASED_MODE = SandboxMode.FULL_ACCESS
_ISOLATED_MODE = SandboxMode.WORKSPACE_WRITE


def _read_only_policy() -> HostExecutionPolicy:
    return HostExecutionPolicy(host_filesystem=HostFilesystemMode.READ_ONLY)


def _snapshot(host_home: Path) -> HostExecutionSnapshot:
    return HostExecutionSnapshot(
        values=(EnvironmentValue(name="HOME", value=str(host_home)),)
    )


def _host_home(tmp_path: Path) -> Path:
    host_home = tmp_path / "host-home"
    host_home.mkdir()
    return host_home


def _process_home(
    tmp_path: Path,
    *,
    sandbox_mode: SandboxMode,
    runtime_identity: str,
) -> tuple[SandboxProcessHome | None, Path]:
    host_home = _host_home(tmp_path)
    return runtime_process_home(
        facts=FilesystemFacts(),
        host_environment=_snapshot(host_home),
        host_execution=_read_only_policy(),
        runtime_root=tmp_path / "runtime",
        merged_root=tmp_path / "merged",
        isolation_released=sandbox_mode.releases_isolation,
    ), host_home


def test_an_isolated_mode_on_a_read_only_host_assembles_process_home(
    tmp_path: Path,
) -> None:
    """workspace-write stays confined. auto and managed_process collapsed into it."""

    process_home, host_home = _process_home(
        tmp_path,
        sandbox_mode=_ISOLATED_MODE,
        runtime_identity="task-isolated",
    )

    assert process_home is not None
    assert process_home.host_home == str(host_home)
    assert process_home.lower == str(host_home)


def test_a_mode_that_releases_isolation_has_no_process_home(
    tmp_path: Path,
) -> None:
    process_home, _assembled_home = _process_home(
        tmp_path,
        sandbox_mode=_RELEASED_MODE,
        runtime_identity="task-released",
    )

    assert process_home is None


def test_isolate_accepts_a_released_profile_without_process_home(
    tmp_path: Path,
) -> None:
    released_mode = _RELEASED_MODE
    process_home, _assembled_home = _process_home(
        tmp_path,
        sandbox_mode=released_mode,
        runtime_identity="task-released",
    )
    workdir = tmp_path / "workdir"
    workdir.mkdir()
    request = IsolationRequest(
        base_cmd=("/bin/true",),
        workdir=workdir,
        runtime_identity="task-released",
        sandbox_profile=SandboxProfile(
            profile_id="released",
            file_read_roots=("/",),
            file_write_roots=("/",),
            process_mode=ProcessMode.ALLOW,
            process_home=process_home,
        ),
    )

    command = select_isolation_backend(
        resolve_boundary_for_mode(None, released_mode)
    ).isolate(request)

    assert command == ("/bin/true",)
