from __future__ import annotations

import re
from collections.abc import Awaitable, Callable

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.plugin.browser import (
    BrowserConfig,
    BrowserSettingsView,
    browser_backend,
)
from perdura.abi.plugin.runtime_settings import ToolRuntimeConfigServicePort

_OC_ENV_PATTERN = re.compile(r'^\$\{oc\.env:([^,}]+),\s*""\}$')


def read_browser_runtime_settings(
    service: ToolRuntimeConfigServicePort,
) -> BrowserSettingsView:
    raw_values = dict(service.read_plugin_config_payload("tool-browser"))
    secrets = service.read_secret_values()
    resolved_values = {
        key: _resolve_oc_env_placeholder(value, secrets)
        for key, value in raw_values.items()
    }
    backend_value = resolved_values.get("backend")
    if backend_value is not None:
        resolved_values["backend"] = browser_backend(
            backend_value,
            location=(
                "perdura.plugins.builtin.browser.runtime_settings."
                "read_browser_runtime_settings"
            ),
            field="tool-browser.backend",
        )
    return BrowserSettingsView.model_validate(resolved_values)


def read_browser_runtime_config(
    service: ToolRuntimeConfigServicePort,
) -> BrowserConfig:
    browser_view = read_browser_runtime_settings(service)
    return BrowserConfig(
        backend=browser_view.backend,
        headless=browser_view.headless,
        has_touch=browser_view.has_touch,
    )


async def read_effective_browser_runtime_config(
    ctx: StepKernelCtx,
    *,
    plugin_name: str,
) -> BrowserConfig:
    service = await ctx.resolve_runtime_config(plugin_name)
    return read_browser_runtime_config(service)


def make_effective_browser_runtime_config_reader(
    owner: str,
) -> Callable[[StepKernelCtx], Awaitable[BrowserConfig]]:
    async def _read(step_ctx: StepKernelCtx) -> BrowserConfig:
        return await read_effective_browser_runtime_config(
            step_ctx,
            plugin_name=owner,
        )

    return _read


def _resolve_oc_env_placeholder(
    value: object,
    secrets: dict[str, str],
) -> object:
    if not isinstance(value, str):
        return value
    match = _OC_ENV_PATTERN.match(value.strip())
    if match is None:
        return value
    env_name = match.group(1).strip()
    return secrets.get(env_name, "")
