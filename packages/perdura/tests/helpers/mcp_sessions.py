"""Explicit session implementation doubles for MCP driver behavior tests."""

from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from types import ModuleType

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.syscall import SyscallResult
from perdura.abi.json import JsonValue, validate_json_object_projection
from perdura.abi.plugin.host_cli import HostCliExecutorPort
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.abi.plugin.mcp_runtime import ExternalToolRuntimeConfig
from perdura.abi.plugin.module_reference import PluginModulePackage
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.plugins.builtin.mcp.sessions import ExternalToolSession

from helpers.builtin_plugins import builtin_implementations
from helpers.handle_work import HandleWorkHost


class FakeMcpSessionModule(ModuleType):
    def __init__(self) -> None:
        super().__init__("test_mcp_session_opener")

    def open_external_tool_session(
        self,
        config: ExternalToolRuntimeConfig,
        *,
        host_cli_executor: HostCliExecutorPort | None = None,
        authorize: Callable[[], Awaitable[None]] | None = None,
    ) -> AbstractAsyncContextManager[ExternalToolSession]:
        raise AssertionError("The test must supply its MCP session")

    def implementations(self) -> PluginImplementations:
        return builtin_implementations("tool-mcp", module_loader=self._load_module)

    def _load_module(self, package: PluginModulePackage, module: str) -> ModuleType:
        del package
        if module != "session_opener":
            raise AssertionError(f"Unexpected MCP implementation: {module!r}")
        return self


async def unrecorded_departure() -> None:
    """A call made on the session itself leaves its queue without a row."""


async def invoke_prepared_mcp(
    registration: KernelOperationRegistration,
    arguments: dict[str, object],
    context: StepKernelCtx,
) -> JsonValue:
    """Drive the registered preparation/admission/effect boundary in tests."""
    if registration.prepare is None:
        raise RuntimeError("MCP effect has no preparation boundary")
    operations = getattr(context, "run_owned_operations", None)
    host = operations if isinstance(operations, HandleWorkHost) else HandleWorkHost()
    result = await host.call(
        registration.prepare,
        registration.name,
        validate_json_object_projection(arguments, location="MCP test operation"),
        context,
        permit=lambda prepared: context.require_permissions(
            prepared.requirements, ownership=prepared.ownership
        ),
    )
    return result.value if isinstance(result, SyscallResult) else result
