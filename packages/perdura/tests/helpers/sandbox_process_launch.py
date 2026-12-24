"""Compile actual standalone Python process sources and bootstrap test peers.

SandboxProcess acquires and owns the native launch lease when it starts. The
compiler helper releases its temporary cwd/capture handles before returning
metadata; it does not export a borrowed descriptor as process authority.
"""

import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from perdura.abi.execution.filesystem_identity import FilesystemNamespace
from perdura.abi.execution.process_boundary import (
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
)
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.execution.python_runtime_source import PythonRuntimeSource
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.execution.task_environment import (
    SealedRuntime,
    production_task_environment_seed,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    shared_task_environment_cache,
)
from perdura.infra.runtime.sandbox import isolated_bootstrap
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_host_execution_policy,
)
from perdura.primitive.identities import ContextId, RunId

from helpers.host_environment import real_host_execution_snapshot
from helpers.native_shell_launch import native_shell_launch


@dataclass(frozen=True)
class CompiledSandboxProcessLaunch:
    plan: CompiledRunSandboxProfile
    task_dotenv: CapturedTaskDotenv
    host_environment: HostExecutionSnapshot
    python_runtime_source: Callable[[], Awaitable[PythonRuntimeSource]]


async def compile_sandbox_process_launch(
    *,
    workdir: Path,
    context_id: ContextId,
    run_id: RunId,
    boundary: ResolvedProcessBoundary,
    runtime_root: Path,
    environment_root: Path,
    media_inputs_root: Path,
    private_root: Path,
    process_registry: ProcessRegistry,
    runtime_ro_paths: tuple[Path, ...] = (),
) -> CompiledSandboxProcessLaunch:
    snapshot = real_host_execution_snapshot()
    policy = resolve_host_execution_policy(HostExecutionPolicy(), boundary)
    owner = SealedRuntime(
        seed=production_task_environment_seed(process_registry),
        runner=process_registry,
        shared_cache=shared_task_environment_cache(workdir),
    )
    # This selects and validates the gate's already prepared runtime. Missing
    # or stale preparation is an error, never an implicit dependency install.
    source = await owner.require_python_runtime_source()
    with native_shell_launch(
        workdir=workdir,
        context_id=context_id,
        run_id=run_id,
        host_environment=snapshot,
        host_execution=policy,
        runtime_ro_paths=tuple(
            dict.fromkeys((*runtime_ro_paths, *source.support_roots))
        ),
        runtime_root=runtime_root,
        environment_root=environment_root,
        media_inputs_root=media_inputs_root,
        private_root=private_root,
        workspace_namespace=FilesystemNamespace.TASK,
        constructor_private_tmp=(
            boundary.kind is ProcessBoundaryKind.BWRAP
            and not boundary.isolation_released
        ),
    ) as prepared:
        return CompiledSandboxProcessLaunch(
            plan=prepared.plan,
            task_dotenv=prepared.task_dotenv,
            host_environment=snapshot,
            python_runtime_source=owner.require_python_runtime_source,
        )


def bootstrap_peer(body: str) -> list[str]:
    """Run the production FD export/ACK before the external fixture protocol."""
    return [
        sys.executable,
        "-I",
        "-S",
        "-c",
        "import runpy, sys; runpy.run_path(sys.argv[1])['export_initial_view'](int(sys.argv.pop())); "
        + body,
        isolated_bootstrap.__file__,
    ]
