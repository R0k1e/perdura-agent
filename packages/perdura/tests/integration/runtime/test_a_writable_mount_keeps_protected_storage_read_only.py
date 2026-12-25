"""A read-write mount stays writable except for protected Context storage.

An operator may mount a directory that holds the instance, such as the Host
home, read-write. Through it the Run writes anywhere, including each Context's
Run workspace and its runtime root. It cannot create a file in `_instance`,
the runtime-environment cache root, another Context's database directory, or
another Run's runtime root, or the Host state beside the Context roots --
except in the instance memory store, the one `_instance` subtree every Run's
profile grants read-write. The
protected set is read from its one authority, and each OS boundary is asserted
with a real process under the Run's profile.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.context_execution import bind_responsible, read_responsible
from helpers.plugin_acquisition_context import CurrentLineage
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.abi.execution.context import ExecutionSettings
from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import SandboxMode
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
    HostFilesystemMode,
    capture_host_execution_snapshot,
)
from perdura.abi.execution.sandbox import (
    ProcessMode,
    SandboxProfile,
    sandbox_profile_allows,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.plugin.capability import AccessScope
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.availability import AgentRole
from perdura.infra.persistence.context.layout import (
    context_runtime_artifacts_root,
    context_runtime_root,
    context_store_path,
    context_workspace_root,
)
from perdura.infra.persistence.instance.protected_storage import (
    protected_storage_directories,
    protected_storage_roots,
)
from perdura.infra.persistence.instance.store_layout import (
    instance_memory_dir,
    instance_private_root,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.runtime.execution.run_sandbox_profile import (
    ContextRunSandboxProfileResolver,
)
from perdura.infra.runtime.sandbox.access_profile import (
    SandboxAccessSeed,
    base_sandbox_profile,
)
from perdura.infra.runtime.sandbox.filesystem_facts import FilesystemFacts
from perdura.infra.runtime.sandbox.isolation import build_bwrap_cmd
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.infra.runtime.sandbox.process_launch import (
    resolve_python_runtime_ro_paths,
)
from perdura.infra.runtime.sandbox.subprocess_launcher import (
    SandboxSubprocessKind,
    build_isolated_subprocess_cmd,
)
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.context.admission import admit_run
from perdura.kernel.context.file_permissions import CurrentFilePolicy
from perdura.kernel.context.filesystem import (
    ContextFilesystemRoots,
    build_context_filesystem_projection,
)
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.resolution import ContextLineage, resolve_context
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.directives import RunActivation
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.legacy.runs import run_by_id
from perdura.kernel.run.models import RunInvocation
from perdura.primitive.identities import ContextId, OperationId, RunId

_seatbelt_required = pytest.mark.skipif(
    platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
    reason="the Seatbelt profile is the macOS realization of the Run boundary",
)
_bwrap_required = pytest.mark.skipif(
    platform.system() != "Linux" or shutil.which("bwrap") is None,
    reason="bwrap is the Linux realization of the Run boundary",
)

# One child that tries to create a file in each directory it is given and
# prints `ok` or `denied:<errno name>` for each.
_CREATE_PROBE = r"""
import errno, json, os, sys

for name, directory in json.loads(sys.argv[1]).items():
    target = os.path.join(directory, "written-by-a-run")
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except OSError as error:
        print(f"{name}=denied:{errno.errorcode.get(error.errno, error.errno)}")
    else:
        os.close(descriptor)
        os.unlink(target)
        print(f"{name}=ok")
"""

# One child that builds a project environment the way an Agent would, with the
# default uv cache, and imports the local package it installed. `--no-config`
# only stops uv from searching the test's temporary parents for configuration,
# which the profile does not let it read.
_UV_PROBE = r"""
import json, subprocess, sys

uv, project, wheel = json.loads(sys.argv[1])
for command in (
    (uv, "venv", "--no-config", "--python", sys.executable, f"{project}/.venv"),
    (uv, "pip", "install", "--no-config", "--python", f"{project}/.venv/bin/python", wheel),
    (f"{project}/.venv/bin/python", "-c", "import run_local_package")):
    completed = subprocess.run(command, capture_output=True, text=True)
    print(f"{command[1]}={completed.returncode}")
    if completed.returncode != 0:
        print(completed.stderr, file=sys.stderr)
"""


class _Layout:
    """A Host home holding the instance and two Context-owned Runs."""

    def __init__(self, base: Path) -> None:
        self.home = base / "home"
        self.host_cache = base / "host-cache"
        self.project = self.home / "projects" / "demo"
        self.instance = self.home / ".perdura"
        self.cache = self.home / "task-environment-cache"
        own_context = ContextId("context-1")
        own_run = RunId("run-1")
        self.runtime_identity = str(own_run)
        other_context = ContextId("context-2")
        self.workdir = context_workspace_root(self.instance, own_context)
        self.runtime_root = context_runtime_root(self.instance, own_context)
        own_runtime_artifacts_root = context_runtime_artifacts_root(
            self.instance, own_context
        )
        self.targets = {
            "mount_elsewhere": self.home / "projects",
            "own_workdir": self.workdir,
            "own_runtime_artifacts": own_runtime_artifacts_root,
            "own_package_cache": self.runtime_root / "package-cache",
            "other_context_run_workdir": context_workspace_root(
                self.instance, other_context
            ),
            "instance_private": instance_private_root(self.instance),
            "instance_memory": instance_memory_dir(self.instance),
            "cache_root": self.cache,
            "own_context_database": context_store_path(self.instance, own_context),
            "other_context_database": context_store_path(self.instance, other_context),
            "other_run_runtime_root": context_runtime_root(
                self.instance, other_context
            ),
            "instance_secrets": self.instance / "secrets",
            "instance_plugins": self.instance / "plugins",
        }
        for directory in (self.host_cache, self.project, *self.targets.values()):
            directory.mkdir(parents=True, exist_ok=True)

    def host_environment(self) -> HostExecutionSnapshot:
        return capture_host_execution_snapshot(
            {"HOME": str(self.home), "XDG_CACHE_HOME": str(self.host_cache)}
        )

    def profile(self) -> SandboxProfile:
        profile = base_sandbox_profile(
            facts=FilesystemFacts(),
            access_seed=SandboxAccessSeed(
                file_read_roots=(str(self.workdir),),
                file_write_roots=(str(self.workdir),),
                process_mode=ProcessMode.ALLOW,
            ),
            workdir=self.workdir,
            runtime_root=self.runtime_root,
            storage_dir=self.workdir,
            capability_roots=(
                (self.home, FileAccess.READ_WRITE),
                (instance_memory_dir(self.instance), FileAccess.READ_WRITE),
            ),
            protected_storage_roots=protected_storage_roots(self.instance, self.cache),
            protected_storage_directories=protected_storage_directories(
                self.instance, self.cache
            ),
            host_environment=self.host_environment(),
        )
        return profile.model_copy(
            update={
                "runtime_rw_paths": tuple(
                    dict.fromkeys(
                        (
                            *profile.runtime_rw_paths,
                            str(self.targets["own_package_cache"].resolve()),
                        )
                    )
                )
            }
        )

    def target_arguments(self) -> str:
        return json.dumps(
            {name: str(path.resolve()) for name, path in self.targets.items()}
        )


def _expected(denial: str) -> dict[str, str]:
    return {
        "mount_elsewhere": "ok",
        "own_workdir": "ok",
        "own_runtime_artifacts": denial,
        "own_package_cache": "ok",
        "other_context_run_workdir": "ok",
        "instance_private": denial,
        "instance_memory": "ok",
        "cache_root": denial,
        "own_context_database": denial,
        "other_context_database": denial,
        "other_run_runtime_root": denial,
        "instance_secrets": denial,
        "instance_plugins": denial,
    }


def _private_read_profile(layout: _Layout) -> SandboxProfile:
    context_id, run_id = ContextId("context-1"), RunId("run-1")
    state = bind_responsible(
        ContextState(
            record=ContextRecord(
                context_id=context_id,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Read",
                instructions="",
            )
        )
    )
    current = CurrentLineage(
        state.record,
    )
    current.grant(
        PermissionRequirement(
            object=FilesystemPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=FilesystemNamespace.HOST,
                owner_context_id=None,
                path=str((layout.home / ".config/gh/hosts.yml").resolve()),
                extent=FilesystemObjectExtent.EXACT,
            ),
            level=PermissionLevel.READ,
        )
    )
    state = state.model_copy(update={"record": current.record})
    lineage = ContextLineage(nodes=(state.record,))
    state = admit_run(
        state,
        RunInvocation(
            context_id=context_id,
            run_id=run_id,
            operation_id=OperationId("private-read"),
        ),
        lineage,
        configuration=resolve_context(lineage),
        responsible=read_responsible(state),
        system_recovery_ceiling=3,
    )
    projection = build_context_filesystem_projection(
        context_id=context_id,
        run_id=run_id,
        roots=ContextFilesystemRoots(
            workspace=layout.workdir,
            shared=layout.workdir / "shared",
            workspace_namespace=FilesystemNamespace.TASK,
            workspace_owner_context_id=context_id,
        ),
        user_root=(
            ContextFilesystemRoots(
                workspace=layout.workdir,
                shared=layout.workdir / "shared",
                workspace_namespace=FilesystemNamespace.TASK,
                workspace_owner_context_id=context_id,
            )
        ).workspace,
        user_namespace=FilesystemNamespace.TASK,
        user_owner_context_id=context_id,
    )
    resolver = ContextRunSandboxProfileResolver(
        instance_root=layout.instance,
        task_environment_cache_root=layout.cache,
        host_environment=layout.host_environment(),
        host_execution=HostExecutionPolicy(
            host_filesystem=HostFilesystemMode.RUNTIME_MINIMAL
        ),
        protected_storage_roots=lambda: protected_storage_roots(
            layout.instance, layout.cache
        ),
        protected_storage_directories=lambda: protected_storage_directories(
            layout.instance, layout.cache
        ),
        sealed_runtime_roots=lambda root: (),
        plugin_packages=lambda activation: (),
    )
    return resolver(
        activation=RunActivation(
            run=run_by_id(state, run_id),
            attempt=AttemptOrdinal(1),
            # full-access releases the filesystem boundary. The protected-read
            # denial is proved under workspace-write.
            settings=ExecutionSettings(sandbox=SandboxMode.WORKSPACE_WRITE),
            file_policy=CurrentFilePolicy(
                instance_id=LOCAL_INSTANCE_ID,
                context_id=context_id,
                goal_epoch=state.record.permission_goal_epoch,
                lineage=lineage,
            ),
        ),
        configuration=run_by_id(state, run_id).configuration,
        projection=projection,
        runtime_root=layout.runtime_root,
        environment_root=layout.workdir / "environment",
        media_inputs_root=layout.workdir / "media-inputs",
        constructor_private_tmp=False,
    ).profile


_READ_PROBE = r"""
import json, pathlib, sys
for name, path in json.loads(sys.argv[1]).items():
    try:
        pathlib.Path(path).read_bytes()
    except OSError:
        print(f"{name}=denied")
    else:
        print(f"{name}=read")
"""


@pytest.mark.asyncio
@_seatbelt_required
async def test_task_reads_its_files_and_host_login_but_no_instance_private_bytes(
    seatbelt_base: Path, process_registry: ProcessRegistry
) -> None:
    layout = _Layout(seatbelt_base)
    targets = {
        "host_login": layout.home / ".config" / "gh" / "hosts.yml",
        "own_file": layout.workdir / "notes.txt",
        "secret": layout.instance / "secrets" / "value.txt",
        "config": layout.instance / "config.yml",
        "database": instance_private_root(layout.instance) / "db" / "domain.db",
        "local_api_token": layout.instance / "local-api-token",
        "sibling": layout.targets["other_context_run_workdir"] / "other.txt",
    }
    for target in targets.values():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("private boundary canary", encoding="utf-8")
    outside_oauth = layout.home / "operator-oauth"
    outside_oauth.mkdir()
    targets["redirected_oauth"] = outside_oauth / "token"
    targets["redirected_oauth"].write_text("private OAuth canary", encoding="utf-8")
    (layout.instance / "mcp-oauth").symlink_to(outside_oauth, target_is_directory=True)
    profile = _private_read_profile(layout)
    # A later-created Instance child must remain private under the frozen profile.
    targets["later_private"] = layout.instance / "later-operator-state" / "token"
    targets["later_private"].parent.mkdir()
    targets["later_private"].write_text("later canary", encoding="utf-8")
    targets["later_database"] = context_store_path(
        layout.instance, ContextId("later-context")
    )
    targets["later_database"].parent.mkdir()
    targets["later_database"].write_text("private database canary", encoding="utf-8")
    refreshed_profile = _private_read_profile(layout)
    for read_profile in (profile, refreshed_profile):
        for name, target in targets.items():
            expected_access = name in {"host_login", "own_file"}
            assert (
                sandbox_profile_allows(
                    read_profile,
                    scope=AccessScope.FILE,
                    op="read",
                    selectors={"path": str(target.resolve())},
                )
                is expected_access
            )
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    command = build_isolated_subprocess_cmd(
        kind=SandboxSubprocessKind.BOOTSTRAP,
        base_cmd=(
            sys.executable,
            "-c",
            _READ_PROBE,
            json.dumps({name: str(path) for name, path in targets.items()}),
        ),
        workdir=layout.workdir,
        runtime_identity=layout.runtime_identity,
        process_boundary=SHARED_LOOPBACK_BOUNDARY,
        sandbox_profile=profile,
        extra_ro_paths=tuple(str(path) for path in runtime_paths),
    )

    outcomes = await _run(
        tuple(command), process_registry=process_registry, env=subprocess_environment()
    )

    assert (
        outcomes
        == {
            "host_login": "read",
            "own_file": "read",
            "secret": "denied",  # pragma: allowlist secret -- expected refusal, no credential
            "config": "denied",
            "database": "denied",
            "local_api_token": "denied",
            "sibling": "denied",
            "later_private": "denied",
            "later_database": "denied",
            "redirected_oauth": "denied",
        }
    )


def test_private_database_refuses_an_ancestor_workspace_grant(tmp_path: Path) -> None:
    layout = _Layout(tmp_path)
    context_root = context_store_path(layout.instance, ContextId("context-1")).parent
    layout.workdir.rename(context_root / "held-workspace")
    layout.workdir.symlink_to(context_root, target_is_directory=True)
    profile = _private_read_profile(layout)

    for target in (
        context_root / "ordinary.txt",
        context_store_path(layout.instance, ContextId("context-1")),
    ):
        assert not sandbox_profile_allows(
            profile, scope=AccessScope.FILE, op="read", selectors={"path": str(target)}
        )


def _darwin_user_temporary_directory() -> str:
    """The per-user temporary directory, which no Seatbelt profile grants.

    `tmp_path` cannot hold the layout: the gate roots it under `/tmp`, which
    Seatbelt grants every Run, so every path would be writable anyway.
    """

    return subprocess.run(
        ("getconf", "DARWIN_USER_TEMP_DIR"),
        env=subprocess_environment(),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _local_wheel(directory: Path) -> Path:
    """A pure-Python wheel that needs no index and no build backend."""

    wheel = directory / "run_local_package-1.0-py3-none-any.whl"
    dist_info = "run_local_package-1.0.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("run_local_package/__init__.py", "VALUE = 1\n")
        archive.writestr(
            f"{dist_info}/METADATA",
            "Metadata-Version: 2.1\nName: run-local-package\nVersion: 1.0\n",
        )
        archive.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\n"
            "Tag: py3-none-any\n",
        )
        archive.writestr(f"{dist_info}/RECORD", "")
    return wheel


@pytest.fixture
def seatbelt_base() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(
        prefix="writable-mount-boundary-", dir=_darwin_user_temporary_directory()
    ) as directory:
        yield Path(directory)


async def _run(
    command: tuple[str, ...],
    *,
    process_registry: ProcessRegistry,
    env: dict[str, str],
    cwd: Path | None = None,
) -> dict[str, str]:
    process = await ManagedProcess.spawn(
        command,
        kind=ManagedProcessKind.PROBE,
        registry=process_registry,
        env=env,
        cwd=None if cwd is None else str(cwd),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        output = await process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        await process.finalize()
    stderr = output.stderr.decode("utf-8", errors="replace")
    assert output.returncode == 0, stderr
    return dict(
        line.split("=", 1)
        for line in output.stdout.decode("utf-8", errors="replace").splitlines()
        if "=" in line
    ) | ({"stderr": stderr} if stderr.strip() else {})


def _seatbelt_command(
    layout: _Layout,
    base_cmd: tuple[str, ...],
    runtime_paths: tuple[Path, ...],
    *,
    extra_ro_paths: tuple[str, ...] = (),
) -> tuple[str, ...]:
    return tuple(
        build_isolated_subprocess_cmd(
            kind=SandboxSubprocessKind.BOOTSTRAP,
            base_cmd=base_cmd,
            workdir=layout.workdir,
            runtime_identity=layout.runtime_identity,
            process_boundary=SHARED_LOOPBACK_BOUNDARY,
            sandbox_profile=layout.profile(),
            extra_ro_paths=(*(str(path) for path in runtime_paths), *extra_ro_paths),
        )
    )


@pytest.mark.asyncio
@_seatbelt_required
async def test_seatbelt_keeps_protected_storage_read_only_under_a_writable_mount(
    seatbelt_base: Path, process_registry: ProcessRegistry
) -> None:
    layout = _Layout(seatbelt_base)
    runtime_paths = tuple(
        await resolve_python_runtime_ro_paths(
            Path(sys.executable), process_registry=process_registry
        )
    )

    outcomes = await _run(
        _seatbelt_command(
            layout,
            (sys.executable, "-c", _CREATE_PROBE, layout.target_arguments()),
            runtime_paths,
        ),
        process_registry=process_registry,
        env=subprocess_environment(),
    )

    assert outcomes == _expected("denied:EPERM")


@pytest.mark.asyncio
@_seatbelt_required
@pytest.mark.environment_install
async def test_seatbelt_lets_a_task_build_a_project_environment_under_the_mount(
    seatbelt_base: Path, process_registry: ProcessRegistry
) -> None:
    """uv uses the Task cache the runtime assigns and writes the project's `.venv`.

    The Host cache directories are no Task root; the composition that builds
    every Task environment names the cache, so it is read from there.
    """

    layout = _Layout(seatbelt_base)
    uv = shutil.which("uv")
    assert uv is not None
    real_uv = Path(uv).resolve()
    wheel = _local_wheel(layout.project)
    task_cache = build_task_process_environment(
        host_environment=layout.host_environment(),
        host_execution=HostExecutionPolicy(),
        task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
        workdir=None,
        runtime={},
    )["XDG_CACHE_HOME"]
    runtime_paths = tuple(
        await resolve_python_runtime_ro_paths(
            Path(sys.executable), process_registry=process_registry
        )
    )

    outcomes = await _run(
        _seatbelt_command(
            layout,
            (
                sys.executable,
                "-c",
                _UV_PROBE,
                json.dumps([str(real_uv), str(layout.project.resolve()), str(wheel)]),
            ),
            runtime_paths,
            extra_ro_paths=(str(real_uv.parent),),
        ),
        process_registry=process_registry,
        env=subprocess_environment(
            HOME=str(layout.home),
            XDG_CACHE_HOME=task_cache,
            PATH=f"{real_uv.parent}{os.pathsep}{os.environ.get('PATH', '')}",
        ),
        cwd=layout.project,
    )

    assert outcomes == {"venv": "0", "pip": "0", "-c": "0"}, outcomes
    assert (Path(task_cache) / "uv").is_dir()
    assert not (layout.host_cache / "uv").exists()


@pytest.mark.asyncio
@_bwrap_required
@pytest.mark.parametrize("runtime_in_private_tmp", (False, True))
async def test_bwrap_keeps_protected_storage_read_only_under_a_writable_mount(
    tmp_path: Path, process_registry: ProcessRegistry, runtime_in_private_tmp: bool
) -> None:
    layout = _Layout(tmp_path)
    if runtime_in_private_tmp:
        runtime_input = tmp_path / "runtime-input"
        runtime_bin = runtime_input / "bin"
        runtime_bin.mkdir(parents=True)
        interpreter = runtime_bin / "python"
        shutil.copy2(Path(sys.executable).resolve(), interpreter)
        (runtime_input / "lib").symlink_to(
            Path(sys.base_prefix) / "lib", target_is_directory=True
        )
        host_private_tmp = tmp_path / "host-private-tmp"
        host_private_tmp.mkdir()
        layout.targets.update(
            runtime_input=runtime_input, host_private_tmp=host_private_tmp
        )
    else:
        interpreter = Path(sys.executable)
    runtime_paths = await resolve_python_runtime_ro_paths(
        interpreter, process_registry=process_registry
    )
    command = build_bwrap_cmd(
        [str(interpreter), "-c", _CREATE_PROBE, layout.target_arguments()],
        layout.workdir,
        extra_ro_paths=[str(path) for path in runtime_paths],
        sandbox_profile=layout.profile(),
    )

    outcomes = await _run(
        tuple(command),
        process_registry=process_registry,
        env=subprocess_environment(),
        cwd=layout.workdir,
    )

    expected = _expected("denied:EROFS")
    if runtime_in_private_tmp:
        expected.update(runtime_input="denied:EROFS", host_private_tmp="denied:ENOENT")
    assert outcomes == expected


pytestmark = pytest.mark.contract_family("runtime.storage")
