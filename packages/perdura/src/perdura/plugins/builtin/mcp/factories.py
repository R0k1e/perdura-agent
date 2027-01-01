"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.mcp.config_provider import McpPluginConfigProvider
from perdura.plugins.builtin.mcp.driver import MCPDriver


def build_mcp_driver(ctx: PluginRuntimeContext) -> MCPDriver:
    return MCPDriver(
        implementations=ctx.implementations,
        host_cli_executor=getattr(
            ctx.shell_runtime,
            "host_cli_executor",
            None,
        ),
        sign_in=ctx.mcp_sign_in,
    )


def build_config_provider(ctx: PluginRuntimeContext) -> McpPluginConfigProvider:
    del ctx
    return McpPluginConfigProvider()
