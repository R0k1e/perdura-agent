from __future__ import annotations

import platform
import shutil
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import instance_cache_for_tests
from helpers.native_shell_launch import native_shell_launch
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_boundary import ProcessBoundaryKind
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.plugin.shell_runtime import AgentShellLaunchOwner
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_runtime_cache_key,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_persistent_shell_session,
)
from perdura.primitive.identities import ContextId, RunId

_bwrap = shutil.which("bwrap")
_bwrap_required = pytest.mark.skipif(
    platform.system() != "Linux" or _bwrap is None,
    reason="real shell runtime mount test requires Linux bubblewrap",
)


@pytest.mark.anyio
@_bwrap_required
async def test_task_python_runtime_is_absent_from_real_shell_boundary(
    tmp_path: Path,
) -> None:
    if _bwrap is None:
        raise RuntimeError("bubblewrap path missing despite active integration test")
    # The Task Python runtime lives in the instance's storage, as the sealed
    # runtime does; the sandbox hides that tree from a launch it did not grant.
    instance_root = tmp_path / "instance"
    task_runtime = instance_root / "task-runtime"
    task_runtime.mkdir(parents=True)
    (task_runtime / "private-runtime-marker").write_text("hidden", encoding="utf-8")

    async with ProcessBroker.running() as broker:
        process_registry = ProcessRegistry(broker)
        try:
            boundary = await ProcessBoundaryResolver(
                process_registry, scratch=process_scratch_for_tests()
            ).resolve()
            assert boundary.kind is ProcessBoundaryKind.BWRAP, boundary.describe()
            execution_workdir = tmp_path / "workspace"
            execution_workdir.mkdir()
            _shell_runtime_cache = instance_cache_for_tests().area(
                CONTEXT_RUNTIME_CACHE_AREA
            )
            _shell_host_environment = real_host_execution_snapshot()
            _shell_host_policy = resolve_host_execution_policy(
                HostExecutionPolicy(), boundary
            )
            with _shell_runtime_cache.hold(
                context_runtime_cache_key(ContextId("shell-python-context")),
                build=Path.mkdir,
                verify=Path.is_dir,
            ) as _shell_runtime_root:
                with native_shell_launch(
                    workdir=execution_workdir,
                    context_id=ContextId("shell-python-context"),
                    run_id=RunId("shell-python-run"),
                    host_environment=_shell_host_environment,
                    host_execution=_shell_host_policy,
                    runtime_ro_paths=(),
                    runtime_root=_shell_runtime_root,
                    instance_root=instance_root,
                ) as _shell_launch:
                    shell = await open_persistent_shell_session(
                        host_environment=_shell_host_environment,
                        host_execution=_shell_host_policy,
                        process_home_registry=ProcessHomeRegistry(process_registry),
                        workdir=execution_workdir,
                        shared_dir=None,
                        context_id=ContextId("shell-python-context"),
                        owner=AgentShellLaunchOwner(RunId("shell-python-run")),
                        process_registry=process_registry,
                        process_boundary=boundary,
                        sandbox_profile=_shell_launch.plan.profile,
                        process_scratch=process_scratch_for_tests(),
                        filesystem_plan=_shell_launch.plan,
                        launch_directory=_shell_launch.directory,
                        task_dotenv=_shell_launch.task_dotenv,
                        context_runtime_cache=_shell_runtime_cache,
                    )
            try:
                completed = await shell.execute(
                    ("test", "!", "-e", str(task_runtime)),
                    timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                )
                stdout, command_stderr, exit_code = (
                    completed.stdout,
                    completed.stderr,
                    completed.exit_code,
                )
            finally:
                await shell.stop()

            assert exit_code == 0, command_stderr
            assert stdout == ""
        finally:
            await process_registry.shutdown_all()


pytestmark = pytest.mark.contract_family("runtime.files")
