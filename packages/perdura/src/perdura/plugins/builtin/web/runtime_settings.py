from __future__ import annotations

from collections.abc import Awaitable, Callable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.runtime_settings import (
    RuntimeConfigSecretBindingMetadataPort,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.web_search_configuration import (
    WebSearchSettingsView,
    project_web_search_config_values,
)


def read_web_search_runtime_settings(
    service: ToolRuntimeConfigServicePort,
) -> WebSearchSettingsView:
    values = WebSearchSettingsView.model_validate(
        service.read_plugin_config_payload("tool-web")
    )
    if not isinstance(service, RuntimeConfigSecretBindingMetadataPort):
        raise TypeError("Search readiness requires declared secret binding metadata")
    bindings = service.read_secret_bindings()
    return project_web_search_config_values(
        values.model_dump(mode="python"), lambda name: name in bindings
    )


async def read_effective_web_search_runtime_settings(
    ctx: StepKernelCtx,
    *,
    plugin_name: str,
) -> WebSearchSettingsView:
    service = await ctx.resolve_runtime_config(plugin_name)
    return read_web_search_runtime_settings(service)


def make_effective_web_search_runtime_settings_reader(
    owner: str,
) -> Callable[[StepKernelCtx], Awaitable[WebSearchSettingsView]]:
    async def _read(step_ctx: StepKernelCtx) -> WebSearchSettingsView:
        return await read_effective_web_search_runtime_settings(
            step_ctx,
            plugin_name=owner,
        )

    return _read
