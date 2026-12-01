"""Registration lifecycle for owner-scoped Plugin registrations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.plugin.surfaces import PluginSurface, PluginSurfaceSet
from perdura.app.plugin_host.registry_contracts import (
    PluginRegistrationSnapshot,
)

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


def unregister_owner(self: PluginRegistry, owner: str) -> None:
    self._loaded_owners.discard(owner)
    self.message_guide_registry.unregister_owner(owner)
    self._message_guide_instance_keys_by_owner.pop(owner, None)
    self._tool_result_source_names_by_owner.pop(owner, None)
    self._plugin_lifecycle_binder.unregister_owner(owner)
    self._plugin_packages_by_version.pop(owner, None)
    self._module_docs_by_owner.pop(owner, None)
    self._module_parents_by_owner.pop(owner, None)
    self._module_tiers_by_owner.pop(owner, None)
    self._top_level_tool_doc_parents_by_owner.pop(owner, None)
    self._module_shape_docs_by_owner.pop(owner, None)
    self._top_level_tool_shape_docs_by_owner.pop(owner, None)
    self._taught_passages_by_owner.pop(owner, None)
    self._skill_taught_passages_by_owner.pop(owner, None)
    self._ports_by_owner.pop(owner, None)
    self._port_providers_by_owner.pop(owner, None)
    owned_config_provider_names = [
        plugin_name
        for plugin_name, provider_owner in self._plugin_config_provider_owners.items()
        if provider_owner == owner
    ]
    for plugin_name in owned_config_provider_names:
        self._plugin_config_providers_by_name.pop(plugin_name, None)
        self._plugin_config_provider_owners.pop(plugin_name, None)
    self._config_projection_binder.unregister_owner(owner)
    data_plane_count = self._data_plane_binder.unregister_owner(owner)
    if data_plane_count:
        self._data_plane_spec_count = max(
            0,
            self._data_plane_spec_count - data_plane_count,
        )
    self.contract_registry.unregister_owner(owner)
    self._unregister_tool_classes(owner)
    self.hook_registry.unregister_owner(owner)
    module_handle_names = tuple(
        name
        for name, stored_owner in self._module_handle_factory_owners.items()
        if stored_owner == owner
    )
    for name in module_handle_names:
        self._module_handle_factories.pop(name, None)
        self._module_handle_factory_owners.pop(name, None)
    memory_names = tuple(
        name
        for name, stored_owner in self._memory_provider_owners.items()
        if stored_owner == owner
    )
    for name in memory_names:
        self.memory_providers.pop(name, None)
        self._memory_provider_owners.pop(name, None)
    self.ui_registry.unregister_owner(owner)
    gateway_names = tuple(
        name
        for name, stored_owner in self._gateway_provider_owners.items()
        if stored_owner == owner
    )
    for name in gateway_names:
        self.gateway_providers.pop(name, None)
        self._gateway_provider_owners.pop(name, None)
        self._gateway_provider_declarers.pop(name, None)
    self.provider_registry.release_owner(owner)


def snapshot(self: PluginRegistry) -> PluginRegistrationSnapshot:
    port_count = sum(len(owner_ports) for owner_ports in self._ports_by_owner.values())
    port_provider_count = sum(
        len(owner_providers)
        for owner_providers in self._port_providers_by_owner.values()
    )
    return PluginRegistrationSnapshot(
        tool_specs=self._tool_spec_count,
        handle_specs=self._handle_spec_count,
        gateway_providers=self._gateway_provider_count,
        hooks=self._hook_count,
        provider_specs=self._provider_spec_count,
        memory_providers=len(self.memory_providers),
        ui_contributions=len(self.ui_registry.list()),
        module_handle_factories=self._module_handle_factory_count,
        ports=port_count,
        port_providers=port_provider_count,
        data_plane_specs=self._data_plane_spec_count,
        message_guide_contributions=len(self.message_guide_registry.registrations()),
    )


def _provided_surfaces_since(
    self: PluginRegistry,
    before: PluginRegistrationSnapshot,
) -> PluginSurfaceSet:
    current = self.snapshot()
    tool_registered = (
        current.tool_specs > before.tool_specs
        or current.handle_specs > before.handle_specs
    )
    return frozenset(
        surface
        for surface, provided in (
            (PluginSurface.TOOL, tool_registered),
            (
                PluginSurface.IM,
                current.gateway_providers > before.gateway_providers,
            ),
            (PluginSurface.HOOK, current.hooks > before.hooks),
            (
                PluginSurface.PROVIDER,
                current.provider_specs > before.provider_specs,
            ),
            (
                PluginSurface.MEMORY,
                current.memory_providers > before.memory_providers,
            ),
            (PluginSurface.UI, current.ui_contributions > before.ui_contributions),
            (
                PluginSurface.PORT,
                current.ports > before.ports
                or current.port_providers > before.port_providers,
            ),
            (
                PluginSurface.DATA_PLANE,
                current.data_plane_specs > before.data_plane_specs,
            ),
            (
                PluginSurface.MESSAGE_GUIDE,
                current.message_guide_contributions
                > before.message_guide_contributions,
            ),
        )
        if provided
    )
