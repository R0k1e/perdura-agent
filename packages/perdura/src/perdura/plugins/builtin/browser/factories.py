"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.browser.config_provider import BrowserPluginConfigProvider
from perdura.plugins.builtin.browser.driver import BrowserDriver
from perdura.plugins.builtin.browser.runtime_settings import (
    make_effective_browser_runtime_config_reader,
)


def build_browser_driver(ctx: PluginRuntimeContext) -> BrowserDriver:
    return BrowserDriver(
        implementations=ctx.implementations,
        config_resolver=make_effective_browser_runtime_config_reader("tool-browser"),
    )


def build_config_provider(ctx: PluginRuntimeContext) -> BrowserPluginConfigProvider:
    del ctx
    return BrowserPluginConfigProvider()
