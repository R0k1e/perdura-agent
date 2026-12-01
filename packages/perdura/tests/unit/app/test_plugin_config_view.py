from dataclasses import dataclass
from pathlib import Path

import pytest
from perdura.abi.context import ContextRevision
from perdura.abi.plugin.configuration import PluginConfigValueSource
from perdura.abi.plugin.manifest import PluginManifest
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.plugin_config_view import plugin_config_view
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.primitive.identities import ContextId


@dataclass(frozen=True)
class SelectedService:
    instance_dir: Path
    registry: PluginRegistry

    def read_plugin_config_payload(self, name: str) -> dict[str, object]:
        if name != "sample":
            raise ValueError("Another package was requested")
        return {"region": "eu"}

    def read_secret_values(self) -> dict[str, str]:
        return {"api_key": "selected-owner-value"}

    def resolve_secret_value(self, name: str) -> str | None:
        return self.read_secret_values().get(name)

    def require_plugin_registry(self) -> PluginRegistry:
        return self.registry

    def secret_backend_kind(self) -> str:
        return "file"

    def secret_configured(self, name: str) -> bool:
        return self.resolve_secret_value(name) is not None


@pytest.mark.parametrize(
    "owner_kind", (OwnerScopeKind.INSTANCE, OwnerScopeKind.CONTEXT)
)
@pytest.mark.parametrize("read_only", (False, True))
def test_config_editor_projects_selected_owner_and_resolver_sources(
    tmp_path: Path, owner_kind: OwnerScopeKind, read_only: bool
) -> None:
    manifest = PluginManifest.model_validate(
        {
            "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
            "name": "sample",
            "version": "1.0.0",
            "description": "Selected configuration",
            "extensions": {
                "dev.perdura": {
                    "config": {
                        "required": [{"name": "api_key", "format": "password"}],
                        "optional": [{"name": "region"}],
                    }
                }
            },
        }
    )
    registry = PluginRegistry()
    origin = ContextRevision(context_id=ContextId("parent"), revision=7)
    sources = (
        PluginConfigValueSource(
            field_name="region",
            owner_kind=OwnerScopeKind.CONTEXT,
            context_origin=origin,
        ),
    )
    view = plugin_config_view(
        manifest=manifest,
        registry=registry,
        service=SelectedService(tmp_path, registry),
        owner_kind=owner_kind,
        owner_id="selected-owner",
        provider_owner=None,
        read_only=read_only,
        local_config=None,
        inherited_sources=sources,
        inheritance_units=(),
        gateway_connections=(),
    )
    assert (view.owner_kind, view.owner_id, view.read_only) == (
        owner_kind,
        "selected-owner",
        read_only,
    )
    assert view.values == {"region": "eu"}
    assert view.required[0].configured is True
    assert view.optional[0].configured is False
    assert view.inherited_sources == sources
    assert view.local_values == {}
