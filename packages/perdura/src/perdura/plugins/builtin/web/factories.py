"""Runtime factories for the package-owned declarations."""

from __future__ import annotations

from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.plugins.builtin.web.config_provider import WebSearchPluginConfigProvider
from perdura.plugins.builtin.web.driver import (
    WebDownloadDriver,
    WebRequestDriver,
    WebSearchDriver,
)
from perdura.plugins.builtin.web.runtime_settings import (
    make_effective_web_search_runtime_settings_reader,
)


def build_web_request_driver(ctx: PluginRuntimeContext) -> WebRequestDriver:
    return WebRequestDriver(implementations=ctx.implementations)


def build_web_search_driver(ctx: PluginRuntimeContext) -> WebSearchDriver:
    return WebSearchDriver(
        host_egress=ctx.egress,
        settings_resolver=make_effective_web_search_runtime_settings_reader("tool-web"),
    )


def build_web_download_driver(ctx: PluginRuntimeContext) -> WebDownloadDriver:
    del ctx
    return WebDownloadDriver()


def build_config_provider(ctx: PluginRuntimeContext) -> WebSearchPluginConfigProvider:
    del ctx
    return WebSearchPluginConfigProvider()
