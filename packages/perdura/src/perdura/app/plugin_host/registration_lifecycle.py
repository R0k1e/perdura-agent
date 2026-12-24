"""Registration lifecycle for owner-scoped Plugin registrations."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


def unregister_owner(self: PluginRegistry, owner: str) -> None:
    self._loaded_owners.discard(owner)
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
    self._data_plane_binder.unregister_owner(owner)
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
