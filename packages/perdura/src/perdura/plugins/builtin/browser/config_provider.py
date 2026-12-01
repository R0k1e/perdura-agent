from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.browser import (
    BrowserSettingsPatch,
    browser_backend,
    project_browser_config_values,
)
from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.configuration import (
    PluginConfigEditorKind,
    PluginConfigNormalization,
)
from perdura.abi.plugin.configuration_port import PluginConfigService
from perdura.abi.plugin.manifest import PluginManifest


class BrowserPluginConfigProvider(PluginConfigProvider):
    @property
    def editor_kind(self) -> PluginConfigEditorKind:
        return PluginConfigEditorKind.BROWSER

    def read_values(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        service: PluginConfigService,
    ) -> dict[str, object]:
        del manifest, service
        return project_browser_config_values(
            stored_values,
            location=(
                "perdura.plugins.builtin.browser.config_provider."
                "BrowserPluginConfigProvider.read_values"
            ),
            field="tool-browser.backend",
        )

    def normalize(
        self,
        *,
        manifest: PluginManifest,
        values: Mapping[str, object],
    ) -> PluginConfigNormalization:
        normalized_values = dict(values)
        backend_value = normalized_values.get("backend")
        if backend_value is not None:
            normalized_values["backend"] = browser_backend(
                backend_value,
                location=(
                    "perdura.plugins.builtin.browser.config_provider."
                    "BrowserPluginConfigProvider.write"
                ),
                field="tool-browser.backend",
            )
        patch = BrowserSettingsPatch.model_validate(normalized_values)
        del manifest
        return PluginConfigNormalization(
            payload={
                "backend": patch.backend.value,
                "headless": patch.headless,
                "has_touch": patch.has_touch,
            },
        )
