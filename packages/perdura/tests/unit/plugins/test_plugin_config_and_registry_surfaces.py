from __future__ import annotations

from helpers.runtime_registries import probe_builtin_plugin_registry
from perdura.abi.plugin.config_provider import PluginConfigProvider
from perdura.abi.plugin.manifest import (
    PluginConfigField,
    PluginConfigSpec,
    PluginManifest,
)
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.surfaces import PluginSurface


class _ConfigRuntimeServiceStub:
    def read_plugin_config_payload(
        self,
        name: str | None = None,
    ) -> dict[str, object]:
        del name
        return {}

    def read_secret_values(self) -> dict[str, str]:
        return {}

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return {}


def test_plugin_config_provider_uses_manifest_config_authority() -> None:
    spec = PluginConfigSpec(
        required=(
            PluginConfigField(
                name="api_key",
                label="API key",
                description="provider key",
                format="password",
                default="",
                examples=("sk-demo",),
                docs_url="https://example.test",
            ),
        ),
        optional=(PluginConfigField(name="region"),),
    )
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "demo-plugin",
            "version": "1.0.0",
            "description": "demo plugin",
            "extensions": {
                "dev.perdura": {
                    "entrypoint": "dev.perdura/plugin.py:register",
                    "config": spec,
                }
            },
        }
    )
    schema = PluginConfigProvider().config_schema(manifest=manifest)

    assert schema == spec
    assert schema.required[0].format == "password"
    assert schema.required[0].examples == ("sk-demo",)


def test_builtin_registry_probe_resolves_config_surfaces() -> None:
    config_tool_registry = probe_builtin_plugin_registry(
        frozenset({PluginSurface.CONFIG, PluginSurface.TOOL})
    )
    config_service = _ConfigRuntimeServiceStub()

    assert config_tool_registry.read_browser_runtime_config(config_service) is not None
    assert config_tool_registry.read_mcp_effective_servers(config_service, ()) == ()
