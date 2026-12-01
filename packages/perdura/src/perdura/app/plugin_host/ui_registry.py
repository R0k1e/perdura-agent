"""Registry for Plugin ABI UI contributions.

UiView declares a dashboard render asset. The Application projects each
registered contribution into the separate Dashboard contract as an app of the
workspace that binds the Plugin.

The same manifest and runtime ABI serves global and job-scoped plugin instances.
The owner scope is carried by PluginInstanceKey and activation state, never by a
separate UI registration mechanism.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path

from perdura.abi.plugin.ownership import PluginInstanceKey
from perdura.abi.plugin.ui import PluginUiRegistration, UiView


class UiContributionRegistry:
    """Registry for UI views contributed by plugin instances."""

    def __init__(self) -> None:
        self._registrations: dict[str, PluginUiRegistration] = {}
        self._registration_ids_by_owner: dict[str, set[str]] = defaultdict(set)

    def register(
        self,
        plugin_name: str,
        view: UiView,
        *,
        owner_key: str,
        instance_key: PluginInstanceKey | None = None,
        plugin_root: Path | None = None,
        dashboard_debug_only: bool = False,
    ) -> None:
        if not plugin_name:
            raise ValueError(
                "UiContributionRegistry.register: plugin_name must be non-empty"
            )
        registration_id = self._registration_id(instance_key, plugin_name)
        if registration_id in self._registrations:
            raise ValueError(
                "UiContributionRegistry.register: duplicate scoped ui id "
                f"plugin_name={plugin_name!r}"
            )
        self._registrations[registration_id] = PluginUiRegistration(
            plugin_name=plugin_name,
            view=view,
            instance_key=instance_key,
            plugin_root=plugin_root,
            dashboard_debug_only=dashboard_debug_only,
        )
        self._registration_ids_by_owner[owner_key].add(registration_id)

    def unregister_owner(self, plugin_name: str) -> None:
        registration_ids = tuple(self._registration_ids_by_owner.pop(plugin_name, ()))
        for registration_id in registration_ids:
            self._registrations.pop(registration_id, None)

    def list(self) -> tuple[PluginUiRegistration, ...]:
        return tuple(self._registrations.values())

    @staticmethod
    def _registration_id(
        instance_key: PluginInstanceKey | None,
        plugin_name: str,
    ) -> str:
        if instance_key is None:
            return plugin_name
        return f"{instance_key.registry_key}:{plugin_name}"


__all__ = [
    "UiContributionRegistry",
]
