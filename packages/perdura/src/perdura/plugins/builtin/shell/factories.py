"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.shell.driver import (
    ShellDriver,
)


def build_shell_driver(ctx: PluginRuntimeContext) -> ShellDriver:
    shell_runtime = ctx.shell_runtime
    return ShellDriver(
        [],
        process_registry=shell_runtime.process_registry,
        open_shell_session=shell_runtime.open_shell_session,
        execution_environment=shell_runtime.execution_environment,
        boundary_violation_detector=shell_runtime.boundary_violation_detector,
        open_task_shell_process=shell_runtime.open_task_shell_process,
        open_external_shell_process=shell_runtime.open_external_shell_process,
    )
