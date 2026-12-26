"""Broker launches consume the acquired directory rather than a later pathname."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.sandbox import (
    SandboxFileBoundary,
    SandboxFileGrant,
    SandboxFileRange,
    SandboxProfile,
)
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.permission import PermissionLevel
from perdura.infra.process.managed_process import ManagedProcess, ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker, ProcessSpawnError
from perdura.infra.process.protocol import ManagedProcessKind
from perdura.infra.runtime.sandbox.filesystem_bind_plan import PlannedFilesystemBinding
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.task_session_namespaces import TaskSessionNamespaces
from perdura.kernel.context.filesystem_sources import (
    FilesystemSourceBinding,
    FilesystemSourceRegistry,
)
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The owned Python workload reads a marker from its inherited directory and installs nothing.",
)
@pytest.mark.anyio
async def test_workload_directory_survives_a_path_replacement(tmp_path: Path) -> None:
    selected = tmp_path / "selected"
    selected.mkdir()
    (selected / "marker").write_text("admitted", encoding="utf-8")
    descriptor = os.open(selected, os.O_RDONLY | os.O_DIRECTORY)
    try:
        selected.rename(tmp_path / "retained")
        selected.mkdir()
        (selected / "marker").write_text("replacement", encoding="utf-8")
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            process = await asyncio.wait_for(
                ManagedProcess.spawn(
                    (
                        sys.executable,
                        "-c",
                        "from pathlib import Path; print(Path('marker').read_text())",
                    ),
                    kind=ManagedProcessKind.PROBE,
                    cwd_descriptor=descriptor,
                    env=subprocess_environment(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    new_session=True,
                    registry=registry,
                ),
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            # Spawn acknowledgement means the acquired child has consumed its
            # independent SCM_RIGHTS copy; it no longer needs our descriptor.
            os.close(descriptor)
            descriptor = -1
            result = await process.communicate(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert result.returncode == 0
            assert result.stdout == b"admitted\n"
            assert (selected / "marker").read_text(encoding="utf-8") == "replacement"
    finally:
        if descriptor >= 0:
            os.close(descriptor)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The owned Python workload would write one temporary marker; invalid cwd admission must prevent it from executing.",
)
@pytest.mark.anyio
async def test_non_directory_source_refuses_before_the_workload_executes(
    tmp_path: Path,
) -> None:
    selected = tmp_path / "selected-file"
    selected.write_bytes(b"file data")
    marker = tmp_path / "unexecuted"
    descriptor = os.open(selected, os.O_RDONLY)
    try:
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            with pytest.raises(NotADirectoryError):
                await asyncio.wait_for(
                    ManagedProcess.spawn(
                        (
                            sys.executable,
                            "-c",
                            "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('executed')",
                            str(marker),
                        ),
                        kind=ManagedProcessKind.PROBE,
                        cwd_descriptor=descriptor,
                        env=subprocess_environment(),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        new_session=True,
                        registry=registry,
                    ),
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
            assert not marker.exists()
            assert os.read(descriptor, 9) == b"file data"
    finally:
        os.close(descriptor)


@pytest.mark.anyio
async def test_failed_workload_exec_does_not_release_the_callers_directory(
    tmp_path: Path,
) -> None:
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        before = os.fstat(descriptor)
        async with ProcessBroker.running() as broker:
            with pytest.raises(ProcessSpawnError):
                await asyncio.wait_for(
                    ManagedProcess.spawn(
                        (str(tmp_path / "absent-executable"),),
                        kind=ManagedProcessKind.PROBE,
                        cwd_descriptor=descriptor,
                        env=subprocess_environment(),
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        new_session=True,
                        registry=ProcessRegistry(broker),
                    ),
                    RUNTIME_OBSERVATION_BUDGET_SECONDS,
                )
            after = os.fstat(descriptor)
            assert (after.st_dev, after.st_ino) == (before.st_dev, before.st_ino)
    finally:
        os.close(descriptor)


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The owned Python workload reports only its own descriptor identities; it installs nothing and acquires no interpreter.",
)
@pytest.mark.anyio
@pytest.mark.parametrize(
    "kind,released",
    [
        (ProcessBoundaryKind.SEATBELT, False),
        (ProcessBoundaryKind.BWRAP, True),
        (ProcessBoundaryKind.BWRAP, False),
    ],
)
async def test_only_construction_receives_the_launch_source_descriptors(
    tmp_path: Path, kind: ProcessBoundaryKind, released: bool
) -> None:
    source = tmp_path / "source"
    source.write_text("launch-source", encoding="utf-8")
    withheld = tmp_path / "withheld"
    withheld.write_text("withheld", encoding="utf-8")
    identity = FilesystemIdentity(
        instance_id=LOCAL_INSTANCE_ID,
        namespace=FilesystemNamespace.HOST,
        owner_context_id=None,
        path=str(source),
    )
    profile = SandboxProfile(
        profile_id="descriptor-handoff",
        file_grants=(
            SandboxFileGrant(
                path=str(source),
                extent=FilesystemObjectExtent.EXACT,
                level=PermissionLevel.READ,
            ),
        ),
        file_refusals=(
            SandboxFileBoundary(
                path=str(withheld), extent=FilesystemObjectExtent.EXACT
            ),
        ),
    )
    filesystem = NativeFilesystemLaunchLease.acquire(
        sources=FilesystemSourceRegistry(
            instance_id=LOCAL_INSTANCE_ID,
            bindings=(FilesystemSourceBinding(native_root=source, identity=identity),),
        ),
        bindings=(
            PlannedFilesystemBinding(
                destination=SandboxFileRange(
                    path=str(source), extent=FilesystemObjectExtent.EXACT
                ),
                identity=identity,
                level=PermissionLevel.READ,
            ),
        ),
        profile=profile,
        process_home_lease=None,
        constructor_private_tmp=sys.platform == "linux",
    )
    namespaces = TaskSessionNamespaces().with_filesystem(
        filesystem,
        process_boundary=ResolvedProcessBoundary(
            kind=kind, isolation_released=released, guarantees=()
        ),
    )
    try:
        expected = {
            (os.fstat(fd).st_dev, os.fstat(fd).st_ino) for fd in filesystem.pass_fds
        }
        program = """import json, os, sys
result = []
for name in os.listdir('/dev/fd' if sys.platform == 'darwin' else '/proc/self/fd'):
    try:
        info = os.fstat(int(name))
    except OSError:
        continue
    result.append([info.st_dev, info.st_ino])
print(json.dumps(result))
"""
        async with ProcessBroker.running() as broker:
            process = await asyncio.wait_for(
                ManagedProcess.spawn(
                    (sys.executable, "-c", program),
                    kind=ManagedProcessKind.PROBE,
                    env=subprocess_environment(),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    pass_fds=namespaces.pass_fds,
                    new_session=True,
                    registry=ProcessRegistry(broker),
                ),
                RUNTIME_OBSERVATION_BUDGET_SECONDS,
            )
            result = await process.communicate(
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            )
            assert result.returncode == 0
            observed = {tuple(item) for item in json.loads(result.stdout)}
            if kind is ProcessBoundaryKind.BWRAP and not released:
                assert observed & expected == expected
            else:
                assert observed.isdisjoint(expected)
            namespaces.require_current()
    finally:
        await namespaces.aclose()
