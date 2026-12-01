"""The Shell runtime services a test gets when it does not shape them itself.

The production composition root binds the startup Host execution snapshot and
policy into the session port, because a Shell Plugin cannot resolve either.
Tests that only need a working port build the same shape from the running
host.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from perdura.abi.execution.process_environment import HostExecutionPolicy
from perdura.infra.persistence.context.layout import CONTEXT_RUNTIME_CACHE_AREA
from perdura.infra.process.host_cli import HostCliExecutor
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import BrokerSpawnedProcess
from perdura.infra.process.protocol import (
    BrokerProcessId,
    ManagedProcessKind,
    ProcessStreamMode,
)
from perdura.infra.runtime.execution.package_preparation import TaskPackagePreparation
from perdura.infra.runtime.execution.task_environment import (
    production_task_environment_seed,
)
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from perdura.infra.runtime.execution.task_environment_registry import (
    TaskEnvironmentRegistry,
)
from perdura.infra.runtime.instance_cache import CacheArea
from perdura.infra.runtime.sandbox.process_home import ProcessHomeRegistry
from perdura.infra.runtime.sandbox.shell_runtime_ports import (
    ShellRuntimeServices,
    bind_external_shell_process_port,
    bind_one_shot_shell_process_port,
    bind_persistent_shell_session_port,
)

from helpers.host_environment import real_host_execution_snapshot
from helpers.instance_cache import instance_cache_for_tests
from helpers.process_scratch import process_scratch_for_tests


class _UnavailableProcessBroker:
    async def spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        process_kind: ManagedProcessKind,
        cwd: str | None,
        env: dict[str, str] | None,
        stdin: ProcessStreamMode,
        stdout: ProcessStreamMode,
        stderr: ProcessStreamMode,
        new_session: bool,
        inherited_descriptors: tuple[int, ...],
        cwd_descriptor: int | None = None,
    ) -> BrokerSpawnedProcess:
        raise RuntimeError(
            "tests.helpers.shell_runtime: metadata-only Shell runtime cannot spawn; "
            f"argv={tuple(argv)!r} process_kind={process_kind!r}"
        )

    def signal_nowait(
        self,
        process_id: BrokerProcessId,
        signal_number: int,
        *,
        process_group: bool,
    ) -> None:
        raise RuntimeError(
            "tests.helpers.shell_runtime: metadata-only Shell runtime has no process; "
            f"process_id={process_id!r} signal_number={signal_number!r} "
            f"process_group={process_group!r}"
        )


class _MoveAside:
    """Retire an actual test environment by renaming its owned directory."""

    def discard(self, tree: Path) -> None:
        tree.rename(tree.with_name(f"{tree.name}.discarded-{uuid.uuid4().hex}"))


def default_shell_runtime_services(
    *,
    process_registry: ProcessRegistry | None = None,
    host_execution: HostExecutionPolicy | None = None,
    context_runtime_cache: CacheArea | None = None,
) -> ShellRuntimeServices:
    selected_process_registry = process_registry or ProcessRegistry(
        _UnavailableProcessBroker()
    )
    scratch = process_scratch_for_tests()
    snapshot = real_host_execution_snapshot()
    policy = host_execution or HostExecutionPolicy()
    runtime_cache = context_runtime_cache or instance_cache_for_tests().area(
        CONTEXT_RUNTIME_CACHE_AREA
    )
    homes = ProcessHomeRegistry(selected_process_registry)
    environments = TaskEnvironmentRegistry(
        seed=production_task_environment_seed(selected_process_registry),
        runner=selected_process_registry,
        shared_cache=SharedTaskEnvironmentCache(
            scratch.directory("shell-environment-cache-")
        ),
        discard=_MoveAside(),
    )
    return ShellRuntimeServices(
        process_registry=selected_process_registry,
        task_environment_registry=environments,
        package_mutation_preparation=TaskPackagePreparation(environments=environments),
        sealed_runtime_distributions=environments.sealed_runtime_distributions,
        host_cli_executor=HostCliExecutor(
            host_environment=snapshot,
            host_execution=policy,
            process_registry=selected_process_registry,
        ),
        open_shell_session=bind_persistent_shell_session_port(
            context_runtime_cache=runtime_cache,
            host_environment=snapshot,
            host_execution=policy,
            process_home_registry=homes,
            process_scratch=scratch,
        ),
        open_task_shell_process=bind_one_shot_shell_process_port(
            context_runtime_cache=runtime_cache,
            host_environment=snapshot,
            host_execution=policy,
            process_home_registry=homes,
            process_scratch=scratch,
            process_registry=selected_process_registry,
        ),
        open_external_shell_process=bind_external_shell_process_port(
            host_environment=snapshot,
            host_execution=policy,
            process_registry=selected_process_registry,
        ),
    )


__all__ = ["default_shell_runtime_services"]
