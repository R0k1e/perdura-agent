"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.primitives.determinism import DeterminismKernelOps
from perdura.plugins.builtin.primitives.execution_provider import (
    PrimitiveExecutionProvider,
)
from perdura.plugins.builtin.primitives.operation_provider import (
    OperationExecutionProvider,
)
from perdura.plugins.builtin.primitives.package_provider import PackageExecutionProvider


def build_primitive_execution_provider(
    ctx: PluginRuntimeContext,
) -> PrimitiveExecutionProvider:
    del ctx
    return PrimitiveExecutionProvider()


def build_operation_execution_provider(
    ctx: PluginRuntimeContext,
) -> OperationExecutionProvider:
    del ctx
    return OperationExecutionProvider()


def build_determinism_kernel_ops(ctx: PluginRuntimeContext) -> DeterminismKernelOps:
    del ctx
    return DeterminismKernelOps()


def build_package_execution_provider(
    ctx: PluginRuntimeContext,
) -> PackageExecutionProvider:
    return PackageExecutionProvider(
        ctx.shell_runtime.package_command,
        runtime_distributions=ctx.shell_runtime.runtime_distributions,
    )
