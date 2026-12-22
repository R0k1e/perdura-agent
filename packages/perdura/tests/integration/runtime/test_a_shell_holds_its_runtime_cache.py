"""A live native Shell owns its runtime entry beyond the Python actor's hold."""

import platform
import shutil
import sys
from contextlib import AsyncExitStack, ExitStack
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.native_shell_launch import native_shell_launch
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.plugin.shell_runtime import AgentShellLaunchOwner
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_runtime_cache_key,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessSpawnError
from perdura.infra.runtime.instance_cache import InstanceCache
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.process_launch import resolve_python_runtime_ro_paths
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_one_shot_shell_process,
    open_persistent_shell_session,
)
from perdura.primitive.identities import ContextId, RunId

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.skipif(
        platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
        reason="These native Shell lifecycle cases exercise the actual Seatbelt backend",
    ),
]

_CONTEXT = ContextId("shell-cache-lifecycle-context")
_RUN = RunId("shell-cache-lifecycle-run")
_OPERATION = "shell-cache-lifecycle-command"


def _build_entry(path: Path) -> None:
    path.mkdir()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", (True, False), ids=("session", "one-shot"))
async def test_a_live_shell_keeps_its_runtime_after_the_actor_releases_it(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    persistent: bool,
) -> None:
    cache_root = tmp_path / "cache"
    snapshot = real_host_execution_snapshot()
    policy = resolve_host_execution_policy(
        HostExecutionPolicy(), SHARED_LOOPBACK_BOUNDARY
    )
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    key = context_runtime_cache_key(_CONTEXT)
    with InstanceCache.open(cache_root) as cache, ExitStack() as actor:
        area = cache.area(CONTEXT_RUNTIME_CACHE_AREA)
        workdir = actor.enter_context(
            area.hold(key, build=_build_entry, verify=Path.is_dir)
        )
        proof = workdir / "proof.txt"
        proof.write_text("runtime source survives", encoding="utf-8")
        original = workdir.stat()
        with native_shell_launch(
            workdir=workdir,
            context_id=_CONTEXT,
            run_id=_RUN,
            host_environment=snapshot,
            host_execution=policy,
            runtime_ro_paths=runtime_paths,
        ) as launch:
            async with AsyncExitStack() as cleanup:
                homes = ProcessHomeRegistry(process_registry)
                cleanup.push_async_callback(homes.aclose)
                if persistent:
                    session = await open_persistent_shell_session(
                        host_environment=snapshot,
                        host_execution=policy,
                        workdir=workdir,
                        shared_dir=None,
                        context_id=_CONTEXT,
                        owner=AgentShellLaunchOwner(_RUN),
                        process_boundary=SHARED_LOOPBACK_BOUNDARY,
                        sandbox_profile=launch.plan.profile,
                        filesystem_plan=launch.plan,
                        launch_directory=launch.directory,
                        task_dotenv=launch.task_dotenv,
                        process_home_registry=homes,
                        process_scratch=process_scratch_for_tests(),
                        process_registry=process_registry,
                        context_runtime_cache=area,
                    )
                    cleanup.push_async_callback(session.stop)
                else:
                    process = await open_one_shot_shell_process(
                        host_environment=snapshot,
                        host_execution=policy,
                        process_home_registry=homes,
                        process_scratch=process_scratch_for_tests(),
                        workdir=workdir,
                        shared_dir=None,
                        context_id=_CONTEXT,
                        run_id=_RUN,
                        process_boundary=SHARED_LOOPBACK_BOUNDARY,
                        sandbox_profile=launch.plan.profile,
                        filesystem_plan=launch.plan,
                        launch_directory=launch.directory,
                        task_dotenv=launch.task_dotenv,
                        process_registry=process_registry,
                        command=(
                            "/bin/sh",
                            "-c",
                            "read line; cat proof.txt; printf updated > proof.txt",
                        ),
                        cwd=workdir,
                        environment={},
                        operation_id=_OPERATION,
                        context_runtime_cache=area,
                    )
                    cleanup.push_async_callback(process.cancel)
                # This is the original actor's actual shared lock, not the
                # additional lifetime lease owned by the Shell constructor.
                actor.close()
                with InstanceCache.open(cache_root):
                    assert workdir.is_dir()
                    assert (workdir.stat().st_dev, workdir.stat().st_ino) == (
                        original.st_dev,
                        original.st_ino,
                    )
                if persistent:
                    result = await session.execute(
                        ("/bin/sh", "-c", "cat proof.txt; printf updated > proof.txt"),
                        timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                    )
                    await session.stop()
                else:
                    result = await process.result(
                        stdin_text="continue",
                        timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS),
                        operation_id=_OPERATION,
                    )
                assert result.exit_code == 0, result.stderr
                assert result.stdout == "runtime source survives"
                assert proof.read_text(encoding="utf-8") == "updated"
        # Closing the Shell, rather than the entire Host/cache, releases the
        # last hold. The next independent opener can now reclaim the entry.
        with InstanceCache.open(cache_root):
            assert not workdir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", (True, False), ids=("session", "one-shot"))
async def test_a_failed_shell_spawn_releases_its_runtime_cache_hold(
    tmp_path: Path,
    process_registry: ProcessRegistry,
    persistent: bool,
) -> None:
    cache_root = tmp_path / "cache"
    snapshot = real_host_execution_snapshot()
    policy = resolve_host_execution_policy(
        HostExecutionPolicy(), SHARED_LOOPBACK_BOUNDARY
    )
    runtime_paths = await resolve_python_runtime_ro_paths(
        Path(sys.executable), process_registry=process_registry
    )
    key = context_runtime_cache_key(_CONTEXT)
    with InstanceCache.open(cache_root) as cache, ExitStack() as actor:
        area = cache.area(CONTEXT_RUNTIME_CACHE_AREA)
        workdir = actor.enter_context(
            area.hold(key, build=_build_entry, verify=Path.is_dir)
        )
        with native_shell_launch(
            workdir=workdir,
            context_id=_CONTEXT,
            run_id=_RUN,
            host_environment=snapshot,
            host_execution=policy,
            runtime_ro_paths=runtime_paths,
        ) as launch:
            homes = ProcessHomeRegistry(process_registry)
            missing_boundary = SHARED_LOOPBACK_BOUNDARY.model_copy(
                update={"executable": tmp_path / "absent-sandbox-executable"}
            )
            try:
                with pytest.raises(ProcessSpawnError):
                    if persistent:
                        await open_persistent_shell_session(
                            host_environment=snapshot,
                            host_execution=policy,
                            workdir=workdir,
                            shared_dir=None,
                            context_id=_CONTEXT,
                            owner=AgentShellLaunchOwner(_RUN),
                            process_boundary=missing_boundary,
                            sandbox_profile=launch.plan.profile,
                            filesystem_plan=launch.plan,
                            launch_directory=launch.directory,
                            task_dotenv=launch.task_dotenv,
                            process_home_registry=homes,
                            process_scratch=process_scratch_for_tests(),
                            process_registry=process_registry,
                            context_runtime_cache=area,
                        )
                    else:
                        await open_one_shot_shell_process(
                            host_environment=snapshot,
                            host_execution=policy,
                            process_home_registry=homes,
                            process_scratch=process_scratch_for_tests(),
                            workdir=workdir,
                            shared_dir=None,
                            context_id=_CONTEXT,
                            run_id=_RUN,
                            process_boundary=missing_boundary,
                            sandbox_profile=launch.plan.profile,
                            filesystem_plan=launch.plan,
                            launch_directory=launch.directory,
                            task_dotenv=launch.task_dotenv,
                            process_registry=process_registry,
                            command=("/bin/sh", "-c", "printf should-not-execute"),
                            cwd=workdir,
                            environment={},
                            operation_id=_OPERATION,
                            context_runtime_cache=area,
                        )
            finally:
                await homes.aclose()
        actor.close()
        with InstanceCache.open(cache_root):
            assert not workdir.exists()
