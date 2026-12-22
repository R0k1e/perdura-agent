"""Behavior: a sandboxed Context Run uses the machine's system software as its user does.

The macOS system tools reach well outside their own binary before they print
anything: the `/usr/bin` developer shims read the developer-directory selector
and then run the real tool from the developer directory, `perl` and `ruby` load
their system libraries, and the developer tools ask the operating system for
the user's temporary directory unless `TMPDIR` names one. Each case runs a real
Task Shell under the Seatbelt profile production renders, so what is proven is
the kernel's answer, and compares it with the same command run by the user.
"""

from __future__ import annotations

import asyncio
import os
import platform
import pwd
import shutil
from pathlib import Path

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import instance_cache_for_tests
from helpers.native_shell_launch import native_shell_launch
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.process_scratch import process_scratch_for_tests
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
)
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

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)

pytestmark = [
    pytest.mark.contract_family("runtime.execution"),
    pytest.mark.skipif(
        platform.system() != "Darwin" or shutil.which("sandbox-exec") is None,
        reason="the Seatbelt boundary and the macOS system software are macOS facts",
    ),
]

# What a user runs every day, spelled as a user spells it. The `/usr/bin`
# spellings are the developer shims whichever tool `PATH` finds first.
_SYSTEM_COMMANDS: tuple[tuple[str, ...], ...] = (
    ("git", "--version"),
    ("/usr/bin/git", "--version"),
    ("make", "--version"),
    ("cc", "--version"),
    ("xcrun", "--find", "cc"),
    ("/usr/bin/python3", "-c", "print(1)"),
    ("perl", "-e", "print 1"),
    ("ruby", "-e", "puts 1"),
)

# The user's own login home, where the login keychain lives whatever `HOME`
# the running process was given.
_LOGIN_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)


def _task_snapshot() -> HostExecutionSnapshot:
    return real_host_execution_snapshot(HOME=str(_LOGIN_HOME))


async def _run_in_context_shell(
    workdir: Path,
    process_registry: ProcessRegistry,
    commands: tuple[tuple[str, ...], ...],
) -> tuple[ShellResult, ...]:
    workdir.mkdir(parents=True, exist_ok=True)
    snapshot = _task_snapshot()
    process_home_registry = ProcessHomeRegistry(process_registry)
    _shell_runtime_cache = instance_cache_for_tests().area(CONTEXT_RUNTIME_CACHE_AREA)
    _shell_host_environment = snapshot
    _shell_host_policy = resolve_host_execution_policy(
        HostExecutionPolicy(), SHARED_LOOPBACK_BOUNDARY
    )
    with _shell_runtime_cache.hold(
        context_runtime_cache_key(ContextId("system-software-context")),
        build=Path.mkdir,
        verify=Path.is_dir,
    ) as _shell_runtime_root:
        with native_shell_launch(
            workdir=workdir,
            context_id=ContextId("system-software-context"),
            run_id=RunId("system-software-run"),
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
                context_id=ContextId("system-software-context"),
                owner=AgentShellLaunchOwner(RunId("system-software-run")),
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


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="Callers supply the fixed system-software observation table: version queries, xcrun path lookup and one-line print programs, never build or install operations.",
)
async def _as_the_user(command: tuple[str, ...]) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=_task_snapshot().mapping(),
    )
    stdout, _stderr = await asyncio.wait_for(
        process.communicate(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    )
    exit_code = await process.wait()
    return (exit_code, stdout.decode().strip())


@pytest.mark.asyncio
async def test_a_run_uses_system_software_as_its_user_does(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    user_results = {
        command: await _as_the_user(command) for command in _SYSTEM_COMMANDS
    }
    # A tool this machine does not have fails for the user too; there is
    # nothing for the Task to match, and it is named rather than hidden.
    present = tuple(
        command
        for command, (exit_code, _stdout) in user_results.items()
        if exit_code == 0
    )
    absent = sorted(
        " ".join(command) for command in set(_SYSTEM_COMMANDS) - set(present)
    )
    if not present:
        pytest.skip(f"no system tool of this case runs for the user here: {absent}")

    task_results = await _run_in_context_shell(
        tmp_path / "system-software", process_registry, present
    )

    observed = {
        " ".join(command): (result.exit_code, result.stdout.strip(), result.stderr)
        for command, result in zip(present, task_results, strict=True)
    }
    expected = {
        " ".join(command): (0, user_results[command][1], "") for command in present
    }
    assert observed == expected, f"absent on this machine: {absent}"


@pytest.mark.asyncio
async def test_credential_stores_and_system_writes_stay_refused(
    tmp_path: Path,
    process_registry: ProcessRegistry,
) -> None:
    login_keychains = _LOGIN_HOME / "Library" / "Keychains"
    if not login_keychains.is_dir():
        pytest.skip(f"this user has no login keychain directory at {login_keychains}")
    refused_commands: tuple[tuple[str, ...], ...] = (
        ("/bin/ls", str(login_keychains)),
        ("/bin/ls", "/Library/Keychains"),
        ("/usr/bin/touch", "/usr/local/perdura-system-write-probe"),
        ("/usr/bin/touch", "/Library/perdura-system-write-probe"),
    )

    results = await _run_in_context_shell(
        tmp_path / "carve-outs", process_registry, refused_commands
    )

    refusals = {
        " ".join(command): (
            result.exit_code != 0,
            "Operation not permitted" in result.stderr,
        )
        for command, result in zip(refused_commands, results, strict=True)
    }
    assert refusals == {" ".join(command): (True, True) for command in refused_commands}
