"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.plugins.builtin.im.config_provider import IMPluginConfigProvider
from perdura.plugins.builtin.im.dashboard_im import build_dashboard_im_spec
from perdura.plugins.builtin.im.execution_provider import IMExecutionProvider
from perdura.plugins.builtin.im.setup_driver import IMSetupDriver


def build_im_execution_provider(ctx: PluginRuntimeContext) -> IMExecutionProvider:
    return IMExecutionProvider(ctx.host_plugin_registry())


def build_im_setup_driver(ctx: PluginRuntimeContext) -> IMSetupDriver:
    del ctx
    return IMSetupDriver()


def build_config_provider(ctx: PluginRuntimeContext) -> IMPluginConfigProvider:
    return IMPluginConfigProvider(plugin_registry=ctx.host_plugin_registry())


def build_gateway(ctx: PluginRuntimeContext) -> IMProviderSpec:
    return build_dashboard_im_spec()
