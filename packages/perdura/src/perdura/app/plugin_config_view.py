"""One editor projection over an explicitly selected Plugin owner."""

from perdura.abi.plugin.configuration import (
    PluginConfigEditorKind,
    PluginConfigInheritanceUnit,
    PluginConfigSnapshot,
    PluginConfigState,
    PluginConfigValueSource,
)
from perdura.abi.plugin.configuration_port import PluginConfigService
from perdura.abi.plugin.manifest import PluginConfigField, PluginManifest
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.contracts.dashboard.plugins import (
    DashboardPluginConfigFieldView,
    DashboardPluginConfigView,
    DashboardRefusedPluginConfigView,
)
from perdura.kernel.plugin_configuration import ValidatedPluginConfig
from pydantic import TypeAdapter

_CONFIG_VIEW = TypeAdapter(DashboardPluginConfigView)


def plugin_config_view(
    *,
    manifest: PluginManifest,
    registry: PluginRegistry,
    service: PluginConfigService,
    owner_kind: OwnerScopeKind,
    owner_id: str,
    provider_owner: str | None,
    read_only: bool,
    local_config: ValidatedPluginConfig | None,
    inherited_sources: tuple[PluginConfigValueSource, ...],
    inheritance_units: tuple[PluginConfigInheritanceUnit, ...],
    gateway_connections: tuple[dict[str, object], ...],
    refused_configuration: DashboardRefusedPluginConfigView | None = None,
) -> DashboardPluginConfigView:
    name = str(manifest.name)
    provider = (
        None
        if provider_owner is None
        else registry.plugin_config_provider_for_owner(name, provider_owner)
    )
    if provider is None:
        payload = service.read_plugin_config_payload(name)
        configured = all(field.name in payload for field in manifest.config.required)
        snapshot = PluginConfigSnapshot(
            plugin_name=manifest.name,
            values=payload,
            config_schema=manifest.config,
            config_state=(
                PluginConfigState.NOT_REQUIRED
                if not manifest.config.required
                else PluginConfigState.READY
                if configured
                else PluginConfigState.REQUIRED
            ),
        )
        editor_kind = PluginConfigEditorKind.GENERIC
    else:
        snapshot = provider.snapshot(
            manifest=manifest,
            service=service,
            gateway_connections=gateway_connections,
        )
        editor_kind = provider.editor_kind

    def field_view(field: PluginConfigField) -> DashboardPluginConfigFieldView:
        return DashboardPluginConfigFieldView(
            name=field.name,
            label=field.label,
            description=field.description,
            format=field.format,
            default=field.default,
            examples=field.examples,
            url=field.docs_url,
            configured=service.secret_configured(field.name),
        )

    return _CONFIG_VIEW.validate_python(
        {
            "name": name,
            "version": manifest.version,
            "owner_kind": owner_kind,
            "owner_id": owner_id,
            "read_only": read_only,
            "editor_kind": editor_kind,
            "values": snapshot.values,
            "runtime_view": snapshot.runtime_view,
            "config_state": (
                snapshot.config_state
                if refused_configuration is None
                else PluginConfigState.REQUIRED
            ),
            "refused_configuration": refused_configuration,
            "required": tuple(
                field_view(field) for field in snapshot.config_schema.required
            ),
            "optional": tuple(
                field_view(field) for field in snapshot.config_schema.optional
            ),
            "local_values": {} if local_config is None else local_config.values,
            "inherited_sources": inherited_sources,
            "inheritance_units": inheritance_units,
            "removals": () if local_config is None else local_config.removals,
        }
    )
