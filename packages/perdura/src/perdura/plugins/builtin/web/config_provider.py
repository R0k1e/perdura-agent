from __future__ import annotations

from collections.abc import Mapping

from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.configuration import (
    PluginConfigEditorKind,
    PluginConfigNormalization,
)
from perdura.abi.plugin.configuration_port import PluginConfigService
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.web_search_configuration import (
    WebSearchSettingsPatch,
    project_web_search_config_values,
)


def _web_plugin_config_entry(
    patch: WebSearchSettingsPatch,
) -> dict[str, object]:
    return {
        "providers": [provider.value for provider in patch.providers],
    }


class WebSearchPluginConfigProvider(PluginConfigProvider):
    @property
    def editor_kind(self) -> PluginConfigEditorKind:
        return PluginConfigEditorKind.WEB_SEARCH

    def read_values(
        self,
        *,
        manifest: PluginManifest,
        stored_values: Mapping[str, object],
        service: PluginConfigService,
    ) -> dict[str, object]:
        return project_web_search_config_values(
            stored_values, service.secret_configured
        ).model_dump(mode="json")

    def normalize(
        self,
        *,
        manifest: PluginManifest,
        values: Mapping[str, object],
    ) -> PluginConfigNormalization:
        patch = WebSearchSettingsPatch.model_validate(dict(values))
        del manifest
        return PluginConfigNormalization.model_validate(
            {"payload": _web_plugin_config_entry(patch)}
        )
