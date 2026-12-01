"""Package binder for owner-scoped Plugin registrations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    MessageGuideContribution,
)
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import (
    OwnerScopeKind,
    PluginInstanceKey,
)
from perdura.app.plugin_host.product_assembly import ProductAssemblyKind
from perdura.app.plugin_host.product_assembly_registry import (
    product_assembly_registry_entries,
)
from perdura.app.plugin_host.registry_contracts import (
    PluginPackageRegistration,
)
from perdura.app.plugin_host.version_order import version_sort_key
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.messaging.presentation_registry import (
    RegisteredMessageGuideContribution,
)
from perdura.primitive.identities import PluginName

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


def register_message_guide_contribution(
    self: PluginRegistry,
    contribution: MessageGuideContribution,
    *,
    owner: str,
    instance_key: PluginInstanceKey | None = None,
) -> None:
    existing_key = self._message_guide_instance_keys_by_owner.get(owner)
    if existing_key is not None and existing_key != instance_key:
        raise ValueError(
            "PluginRegistry.register_message_guide_contribution: owner has "
            f"conflicting PluginInstanceKey; owner={owner!r} "
            f"existing={existing_key!r} received={instance_key!r}"
        )
    if instance_key is not None:
        self._message_guide_instance_keys_by_owner[owner] = instance_key
    self.message_guide_registry.register(contribution, owner=owner)


def register_tool_result_source_name(
    self: PluginRegistry, *, owner: str, source_name: str
) -> None:
    """Bind a scoped registration owner to its package-declared Message source."""

    if not owner.strip():
        raise ValueError(
            "PluginRegistry.register_tool_result_source_name requires an owner"
        )
    normalized = PluginName(source_name.strip())
    if not normalized:
        raise ValueError(
            "PluginRegistry.register_tool_result_source_name requires a source name"
        )
    existing = self._tool_result_source_names_by_owner.get(owner)
    if existing is not None and existing != normalized:
        raise ValueError(
            "PluginRegistry.register_tool_result_source_name: owner has a "
            f"conflicting package name; owner={owner!r} existing={existing!r} "
            f"received={normalized!r}"
        )
    self._tool_result_source_names_by_owner[owner] = normalized


def resolve_message_guide_contributions(
    self: PluginRegistry,
    target: MessageName,
    *,
    excluded_owners: frozenset[str] = frozenset(),
) -> tuple[RegisteredMessageGuideContribution, ...]:
    return self.message_guide_registry.resolve(
        target,
        excluded_owners=excluded_owners,
    )


def excluded_message_guide_owners(
    self: PluginRegistry, *, configuration: ResolvedContext
) -> frozenset[str]:
    return frozenset(
        entry.owner
        for entry in self.message_guide_registry.registrations()
        if not entry.owner.startswith("core.")
        and not self._is_message_guide_owner_effective(
            owner=entry.owner, configuration=configuration
        )
    )


def _is_message_guide_owner_effective(
    self: PluginRegistry, *, owner: str, configuration: ResolvedContext
) -> bool:
    key = self._message_guide_instance_keys_by_owner.get(owner)
    if key is None:
        return any(
            item.binding is not None and item.name == owner
            for item in configuration.plugins
        )
    if key.owner_kind is not OwnerScopeKind.CONTEXT:
        return False
    selected = next(
        (item for item in configuration.plugins if item.name == key.name), None
    )
    if selected is None or selected.binding is None:
        return False
    package = self.plugin_package(key.name, key.plugin_version)
    return (
        selected.origin.context_id == key.owner_id
        and str(selected.binding.version) == key.plugin_version
        and package is not None
        and package.content_digest == selected.binding.content_digest
    )


def record_plugin_package(
    self: PluginRegistry,
    registration: PluginPackageRegistration,
) -> None:
    """Atomically install one consistent package/catalog projection."""

    name = registration.manifest.name
    version = registration.manifest.version
    existing = self._plugin_packages_by_version.get(name, {}).get(version)
    if existing is not None:
        if existing.identity() != registration.identity():
            raise ValueError(
                "PluginRegistry.record_plugin_package conflicting package identity; "
                f"name={name!r} version={version!r} "
                f"existing_root={str(existing.root)!r} "
                f"received_root={str(registration.root)!r}"
            )
        if (
            existing.provided_surfaces != registration.provided_surfaces
            or existing.validation_diagnostics != registration.validation_diagnostics
        ):
            raise ValueError(
                "PluginRegistry.record_plugin_package conflicting package "
                "validation projection; "
                f"name={name!r} version={version!r}"
            )
        return
    self._plugin_packages_by_version[name][version] = registration


def plugin_package(
    self: PluginRegistry,
    name: str,
    plugin_version: str,
) -> PluginPackageRegistration | None:
    packages = self._plugin_packages_by_version.get(name, {})
    return packages.get(plugin_version)


def resolve_system_plugin_instance(
    self: PluginRegistry,
    plugin_name: str,
) -> PluginInstanceKey | None:
    packages = tuple(self._plugin_packages_by_version.get(plugin_name, {}).values())
    loaded = tuple(
        package for package in packages if self.has_owner(str(package.manifest.name))
    )
    if len(loaded) != 1:
        return None
    package = loaded[0]
    return PluginInstanceKey(
        owner_kind=OwnerScopeKind.INSTANCE,
        owner_id="system",
        name=plugin_name,
        plugin_version=str(package.manifest.version),
    )


def list_plugin_packages(self: PluginRegistry) -> tuple[PluginPackageRegistration, ...]:
    return tuple(
        registration
        for name in sorted(self._plugin_packages_by_version)
        for _, registration in sorted(
            self._plugin_packages_by_version[name].items(),
            key=lambda entry: version_sort_key(entry[0]),
        )
    )


def mark_owner_loaded(self: PluginRegistry, owner: str) -> None:
    if not owner:
        raise ValueError("PluginRegistry.mark_owner_loaded requires a non-empty owner")
    self._loaded_owners.add(owner)


def has_owner(self: PluginRegistry, owner: str) -> bool:
    return owner in self._loaded_owners


def _active_product_plugin_name(
    self: PluginRegistry,
    *,
    kind: ProductAssemblyKind,
    selected_name: str,
) -> str:
    registry_entries = self._product_assembly_entries(kind)
    normalized_name = selected_name.strip()
    if normalized_name:
        if normalized_name in registry_entries:
            return normalized_name
        return ""
    if len(registry_entries) != 1:
        return ""
    return next(iter(registry_entries))


def resolve_product_runtime(
    self: PluginRegistry,
    *,
    kind: ProductAssemblyKind,
    selected_name: str,
) -> MemoryRuntime | None:
    registry_entries = self._product_assembly_entries(kind)
    active_name = self._active_product_plugin_name(
        kind=kind,
        selected_name=selected_name,
    )
    if not active_name:
        return None
    provider = registry_entries.get(active_name)
    if provider is None:
        raise ValueError(
            "PluginRegistry.resolve_product_runtime: configured product plugin "
            f"kind={kind.value!r} name={active_name!r} is not registered"
        )
    return provider


def _product_assembly_entries(
    self: PluginRegistry,
    kind: ProductAssemblyKind,
) -> dict[str, MemoryRuntime]:
    return dict(
        product_assembly_registry_entries(
            kind=kind,
            memory_providers=self.memory_providers,
        )
    )


def loaded_owners_in_scope(self: PluginRegistry, scope_key: str) -> tuple[str, ...]:
    """Every loaded registration owner holding this Plugin's slot at one scope."""

    prefix = f"{scope_key}:"
    return tuple(
        sorted(owner for owner in self._loaded_owners if owner.startswith(prefix))
    )
