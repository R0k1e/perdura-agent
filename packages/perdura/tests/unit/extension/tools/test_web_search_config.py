"""Behavior tests for web.search provider readiness and stored-config reads."""

from __future__ import annotations

import pytest
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import IMProfileOwner, OwnerScopeKind
from perdura.abi.plugin.provider_search import WebSearchProvider
from perdura.abi.plugin.security import SecretBindingMetadata
from perdura.abi.plugin.web_search_configuration import (
    WebSearchSettingsPatch,
    web_search_ready_providers,
)
from perdura.app.plugin_config_view import plugin_config_view
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.runtime_config_binding import ProjectedRuntimeConfigService
from perdura.contracts.dashboard.plugins import DashboardWebSearchConfigValuesView
from perdura.plugins.builtin.web.config_provider import WebSearchPluginConfigProvider
from perdura.plugins.builtin.web.runtime_settings import (
    read_web_search_runtime_settings,
)
from perdura.primitive.identities import (
    ContextId,
    SecretBindingId,
    SecretName,
)


class _UnknownProviderRuntimeConfig:
    def read_plugin_config_payload(self, _plugin_name: str) -> dict[str, object]:
        return {
            "providers": ["openai_codex"],
        }

    def read_secret_values(self) -> dict[str, str]:
        return {}


class _MetadataRuntimeConfig:
    """A configuration-port peer with declared bindings and no value access."""

    def read_plugin_config_payload(self, _plugin_name: str) -> dict[str, object]:
        return {"providers": ["jina"]}

    def read_secret_bindings(self) -> dict[str, SecretBindingMetadata]:
        return {
            "JINA_API_KEY": SecretBindingMetadata(
                name=SecretName("JINA_API_KEY"),
                owner=IMProfileOwner.context(ContextId("declaring-parent")),
                binding_identity=SecretBindingId("readiness-binding"),
            )
        }

    def read_secret_values(self) -> dict[str, str]:
        raise AssertionError("Readiness attempted to materialize credential values")


def test_runtime_readiness_works_without_credential_value_access() -> None:
    observed = read_web_search_runtime_settings(_MetadataRuntimeConfig())

    assert observed.providers == (WebSearchProvider.JINA,)
    assert observed.configured_keys == ("jina_api_key",)
    assert observed.ready_providers == (WebSearchProvider.JINA,)


def test_ready_providers_includes_api_key_provider_with_stored_secret() -> None:
    ready = web_search_ready_providers(frozenset({"JINA_API_KEY"}))
    assert WebSearchProvider.JINA in ready
    assert WebSearchProvider.PROVIDER not in ready


def test_ready_providers_excludes_provider_search_backend() -> None:
    assert WebSearchProvider.PROVIDER not in web_search_ready_providers(frozenset())


def test_ready_providers_empty_when_nothing_configured() -> None:
    assert web_search_ready_providers(frozenset()) == ()


def test_ready_providers_reports_api_key_provider_only() -> None:
    ready = web_search_ready_providers(frozenset({"BRAVE_API_KEY"}))
    assert ready == (WebSearchProvider.BRAVE,)


def test_tool_web_providers_reject_provider_search_backend() -> None:
    with pytest.raises(ValueError, match="API-key providers"):
        WebSearchSettingsPatch.model_validate({"providers": ["provider"]})


def test_runtime_settings_reject_unknown_stored_provider() -> None:
    with pytest.raises(ValueError, match="providers"):
        read_web_search_runtime_settings(_UnknownProviderRuntimeConfig())


def test_context_web_config_view_uses_binding_metadata_without_value_access(
    tmp_path,
) -> None:
    registry = PluginRegistry()
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "tool-web",
            "version": "1.0.0",
            "description": "Web configuration",
            "extensions": {
                "dev.perdura": {
                    "config": {
                        "optional": [{"name": "JINA_API_KEY", "format": "password"}]
                    }
                }
            },
        }
    )
    registry.register_plugin_config_provider(
        WebSearchPluginConfigProvider(),
        owner="selected-web-owner",
        plugin_name="tool-web",
    )
    metadata = SecretBindingMetadata(
        name=SecretName("JINA_API_KEY"),
        owner=IMProfileOwner.context(ContextId("declaring-parent")),
        binding_identity=SecretBindingId("snapshot-web-binding"),
    )

    class MetadataView(ProjectedRuntimeConfigService):
        def secret_configured(self, name):
            return name in self.read_secret_bindings()

    service = MetadataView(
        payload={"providers": ["jina"]},
        secret_bindings={"JINA_API_KEY": metadata},
        secret_value_reader=lambda: (_ for _ in ()).throw(
            PermissionError("Metadata view cannot materialize secrets")
        ),
    )
    view = plugin_config_view(
        manifest=manifest,
        registry=registry,
        service=service,
        owner_kind=OwnerScopeKind.CONTEXT,
        owner_id="selected-context",
        provider_owner="selected-web-owner",
        read_only=False,
        local_config=None,
        inherited_sources=(),
        inheritance_units=(),
        gateway_connections=(),
    )
    assert isinstance(view.values, DashboardWebSearchConfigValuesView)
    assert view.values.configured_keys == ("jina_api_key",)
    assert view.values.ready_providers == (WebSearchProvider.JINA,)
    assert view.optional[0].configured is True
    with pytest.raises(PermissionError):
        service.read_secret_values()
