"""Behavior: a sandboxed Context Run's Shell runs `sh` like the Host does.

On macOS `/bin/sh` is a trampoline: before it runs a shell it reads the
`/private/var/select/sh` symlink to learn which one. Every `sh -c`, and so
every `subprocess` call with `shell=True`, `os.system`, and build tool that
shells out, goes through it. These cases run a real Shell session under the
Seatbelt profile production renders, so what is proven is the kernel's answer.
"""

from __future__ import annotations

import platform
import shutil
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import instance_cache_for_tests
from helpers.native_shell_launch import native_shell_launch
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.abi.plugin.shell_runtime import AgentShellLaunchOwner
from perdura.abi.tool.results import ShellResult
from perdura.infra.persistence.context.layout import (
    CONTEXT_RUNTIME_CACHE_AREA,
    context_runtime_cache_key,
)
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    resolve_host_execution_policy,
)
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.tool_runtime_configuration import (
    open_persistent_shell_session,
)
from perdura.primitive.identities import ContextId, RunId

pytestmark = [
    pytest.mark.contract_family("runtime.sandbox"),
    pytest.mark.skipif(
        platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
        reason="the /bin/sh trampoline and its selector are macOS facts",
    ),
]


async def _run_in_context_shell(
    workdir: Path,
    process_registry: ProcessRegistry,
    commands: tuple[tuple[str, ...], ...],
) -> tuple[ShellResult, ...]:
    workdir.mkdir(parents=True, exist_ok=True)
    snapshot = real_host_execution_snapshot()
    process_home_registry = ProcessHomeRegistry(process_registry)
    _shell_runtime_cache = instance_cache_for_tests().area(CONTEXT_RUNTIME_CACHE_AREA)
    _shell_host_environment = snapshot
    _shell_host_policy = resolve_host_execution_policy(
        HostExecutionPolicy(), SHARED_LOOPBACK_BOUNDARY
    )
    with _shell_runtime_cache.hold(
        context_runtime_cache_key(ContextId("sandboxed-sh-context")),
        build=Path.mkdir,
        verify=Path.is_dir,
    ) as _shell_runtime_root:
        with native_shell_launch(
            workdir=workdir,
            context_id=ContextId("sandboxed-sh-context"),
            run_id=RunId("sandboxed-sh-run"),
            host_environment=_shell_host_environment,
            host_execution=_shell_host_policy,
            runtime_ro_paths=(),
            runtime_root=_shell_runtime_root,
        ) as _shell_launch:
            shell = await open_persistent_shell_session(
                host_environment=_shell_host_environment,
                host_execution=_shell_host_policy,
                workdir=workdir,
                shared_dir=None,
                context_id=ContextId("sandboxed-sh-context"),
                owner=AgentShellLaunchOwner(RunId("sandboxed-sh-run")),
                process_boundary=SHARED_LOOPBACK_BOUNDARY,
                sandbox_profile=_shell_launch.plan.profile,
                process_home_registry=process_home_registry,
                process_registry=process_registry,
                process_scratch=process_scratch_for_tests(),
                filesystem_plan=_shell_launch.plan,
                launch_directory=_shell_launch.directory,
                task_dotenv=_shell_launch.task_dotenv,
                context_runtime_cache=_shell_runtime_cache,
            )
    try:
        return tuple(
            [
                await shell.execute(
                    command, timeout=int(RUNTIME_OBSERVATION_BUDGET_SECONDS)
                )
                for command in commands
            ]
        )
    finally:
        await shell.stop()
        await process_home_registry.aclose()


@pytest.mark.asyncio
async def test_a_sandboxed_task_runs_sh_without_a_boundary_refusal(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    (sh_result, sh_script_result) = await _run_in_context_shell(
        tmp_path / "sandboxed-sh",
        process_registry,
        (
            ("sh", "-c", "echo ok"),
            ("/bin/sh", "-c", 'printf "%s" "$(echo nested)"'),
        ),
    )

    assert (sh_result.exit_code, sh_result.stdout, sh_result.stderr) == (0, "ok", "")
    assert (
        sh_script_result.exit_code,
        sh_script_result.stdout,
        sh_script_result.stderr,
    ) == (0, "nested", "")


@pytest.mark.asyncio
async def test_the_sh_selector_link_resolves_inside_the_sandbox(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    (link_result,) = await _run_in_context_shell(
        tmp_path / "sandboxed-select",
        process_registry,
        (("/usr/bin/readlink", "/private/var/select/sh"),),
    )

    host_selected_shell = str(Path("/private/var/select/sh").readlink())
    assert (link_result.exit_code, link_result.stdout) == (0, host_selected_shell)
