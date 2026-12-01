"""Capability binder for owner-scoped Plugin registrations."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigInheritanceUnit,
    RegisteredPluginConfigProvider,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.hooks import Hook, HookPhase
from perdura.abi.plugin.implementation import PluginImplementationReference
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    PluginContributionOwner,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortBinding,
    PluginPortProvider,
)
from perdura.abi.plugin.provider import (
    ProviderCapability,
    ProviderDescriptor,
    ProviderSpec,
)
from perdura.abi.plugin.ui import (
    PluginUiRegistration,
    UiView,
)
from perdura.app.plugin_host.hooks import OwnedHookBinding

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


def register_gateway(
    self: PluginRegistry,
    spec: IMProviderSpec,
    *,
    owner: str = "",
    declared_by: str,
) -> None:
    """Bind one platform to the single Plugin package that declares it.

    A gateway declaration carries Host capabilities the package closed over,
    so two builds of the same declaration are never equal as values. The
    declaring package name is what stays the same across the scopes that
    activate it, and a second package claiming the platform is the only
    conflict this table can have.
    """

    if not declared_by:
        raise ValueError(
            "PluginRegistry.register_gateway: declared_by must name the "
            f"declaring plugin; platform={spec.platform!r} owner={owner!r}"
        )
    declarer = self._gateway_provider_declarers.get(spec.platform)
    if declarer is not None:
        if declarer == declared_by:
            return
        raise ValueError(
            "PluginRegistry.register_gateway duplicate gateway "
            f"{spec.platform!r}; declared_by={declared_by!r} "
            f"already_declared_by={declarer!r}"
        )
    self.gateway_providers[spec.platform] = spec
    self._gateway_provider_declarers[spec.platform] = declared_by
    if owner:
        self._gateway_provider_owners[spec.platform] = owner
    self._gateway_provider_count += 1


def require_gateway_spec(self: PluginRegistry, platform: str) -> IMProviderSpec:
    spec = self.gateway_providers.get(platform)
    if spec is None:
        raise ValueError(f"im.profile.start: unknown platform {platform!r}")
    return spec


def resolve_delivery_policy(self: PluginRegistry, provider: str) -> DeliveryPolicy:
    return self.require_gateway_spec(provider).delivery_policy


def list_gateway_specs(self: PluginRegistry) -> tuple[IMProviderSpec, ...]:
    return tuple(
        self.gateway_providers[name] for name in sorted(self.gateway_providers)
    )


def list_catalog_provider_names(self: PluginRegistry) -> tuple[str, ...]:
    return self.provider_registry.list_catalog_provider_names(
        chain=INSTANCE_CONFIGURATION_CHAIN
    )


def list_provider_descriptors(self: PluginRegistry) -> tuple[ProviderDescriptor, ...]:
    return self.provider_registry.list_provider_descriptors(
        chain=INSTANCE_CONFIGURATION_CHAIN
    )


def resolve_provider_capability(
    self: PluginRegistry,
    provider_name: str,
) -> ProviderCapability | None:
    return self.provider_registry.resolve_capability(
        provider_name, chain=INSTANCE_CONFIGURATION_CHAIN
    )


def provider_implementations(
    self: PluginRegistry, provider_name: str
) -> tuple[PluginImplementationReference[object], ...]:
    spec = self.provider_registry.get(provider_name, chain=INSTANCE_CONFIGURATION_CHAIN)
    return () if spec is None else spec.implementations


def list_plugin_providers_for_owner(
    self: PluginRegistry, owner: str
) -> tuple[ProviderSpec, ...]:
    return self.provider_registry.specs_for_owner(owner)


def register_hook(
    self: PluginRegistry,
    phase: HookPhase,
    hook: Hook,
    *,
    tool_names: frozenset[str] = frozenset(),
    owner: str = "",
) -> None:
    self.hook_registry.register_hook(phase, hook, tool_names=tool_names, owner=owner)
    self._hook_count += 1


def register_provider(
    self: PluginRegistry,
    spec: ProviderSpec,
    *,
    owner: str,
    scope: PluginContributionOwner,
) -> None:
    self.provider_registry.register(spec, owner=owner, scope=scope)
    self._provider_spec_count += 1


def register_memory(
    self: PluginRegistry, provider: MemoryRuntime, *, owner: str = ""
) -> None:
    registry_name = owner or provider.name
    # One instance admits one Memory runtime. The same provider registering
    # once per owner scope is that one runtime, not a second surface; a
    # differently named provider is the collision Job Memory's single
    # directory cannot absorb positionally.
    conflicting = tuple(
        name
        for name, registered in self.memory_providers.items()
        if registered.name != provider.name
    )
    if conflicting:
        raise ValueError(
            "PluginRegistry.register_memory: an instance admits exactly one "
            "memory surface; "
            f"registered={conflicting[0]!r} "
            f"registered_provider={self.memory_providers[conflicting[0]].name!r} "
            f"rejected={registry_name!r} rejected_provider={provider.name!r}"
        )
    if registry_name in self.memory_providers:
        raise ValueError(
            "PluginRegistry.register_memory: duplicate memory provider "
            f"name={registry_name!r}"
        )
    self.memory_providers[registry_name] = provider
    if owner:
        self._memory_provider_owners[registry_name] = owner
    self._memory_provider_count += 1


def register_ui(
    self: PluginRegistry,
    view: UiView,
    *,
    owner: str,
    plugin_name: str,
    instance_key: PluginInstanceKey | None = None,
    plugin_root: Path | None = None,
    dashboard_debug_only: bool = False,
) -> None:
    self.ui_registry.register(
        plugin_name,
        view,
        owner_key=owner,
        instance_key=instance_key,
        plugin_root=plugin_root,
        dashboard_debug_only=dashboard_debug_only,
    )
    self._ui_contribution_count += 1


def register_port(
    self: PluginRegistry,
    port: PluginPort,
    *,
    owner: str,
) -> None:
    if not owner:
        raise ValueError("PluginRegistry.register_port: owner must be non-empty")
    existing = self._ports_by_owner[owner].get(port.name)
    if existing is not None:
        raise ValueError(
            "PluginRegistry.register_port: duplicate port name "
            f"owner={owner!r} name={port.name!r}"
        )
    self._ports_by_owner[owner][port.name] = port
    self._port_count += 1


def list_plugin_ui_contributions(
    self: PluginRegistry,
) -> tuple[PluginUiRegistration, ...]:
    return tuple(self.ui_registry.list())


def register_plugin_port_binding(
    self: PluginRegistry,
    binding: PluginPortBinding,
) -> None:
    self._port_bindings[binding.binding_id] = binding


def resolve_plugin_port_binding(
    self: PluginRegistry,
    binding_id: str,
) -> PluginPortBinding | None:
    return self._port_bindings.get(binding_id)


def register_port_provider(
    self: PluginRegistry,
    provider: PluginPortProvider,
    *,
    owner: str,
) -> None:
    owner_ports = self._ports_by_owner.get(owner, {})
    port = owner_ports.get(provider.port_name)
    if port is None:
        raise ValueError(
            "PluginRegistry.register_port_provider: provider port is not registered "
            f"owner={owner!r} port_name={provider.port_name!r}"
        )
    existing = self._port_providers_by_owner[owner].get(provider.port_name)
    if existing is not None and existing != provider:
        raise ValueError(
            "PluginRegistry.register_port_provider: duplicate provider "
            f"owner={owner!r} port_name={provider.port_name!r}"
        )
    if existing is None:
        self._port_provider_count += 1
    self._port_providers_by_owner[owner][provider.port_name] = provider


def register_plugin_config_provider(
    self: PluginRegistry,
    provider: RegisteredPluginConfigProvider,
    *,
    owner: str,
    plugin_name: str | None = None,
) -> None:
    if not owner:
        raise ValueError(
            "PluginRegistry.register_plugin_config_provider: owner must be non-empty"
        )
    target_name = (plugin_name or owner).strip()
    if not target_name:
        raise ValueError(
            "PluginRegistry.register_plugin_config_provider: plugin_name must be non-empty"
        )
    existing = self._plugin_config_providers_by_name.get(target_name)
    if existing is not None and existing != provider:
        raise ValueError(
            "PluginRegistry.register_plugin_config_provider: duplicate provider "
            f"plugin_name={target_name!r}"
        )
    self._plugin_config_providers_by_name[target_name] = provider
    self._plugin_config_provider_owners[target_name] = owner


def plugin_config_provider_for_owner(
    self: PluginRegistry,
    plugin_name: str,
    owner: str,
) -> RegisteredPluginConfigProvider | None:
    provider = self._plugin_config_providers_by_name.get(plugin_name)
    if (
        provider is not None
        and self._plugin_config_provider_owners.get(plugin_name) == owner
    ):
        return provider
    # A gateway platform's editor is registered once, by the package that
    # declares the host-wide surface, and applies to every platform it
    # covers at every scope. Comparing the caller's owner against the
    # registrar would answer this question with an unrelated fact, so a
    # platform's own scope key never matched and no gateway configuration
    # could be shaped. ``plugin_config_inheritance_units`` already keys on
    # the platform alone; this is the same knowledge.
    if plugin_name in self.gateway_providers:
        return self._im_config_provider
    return None


def plugin_config_inheritance_units(
    self: PluginRegistry,
    plugin_name: str,
) -> tuple[PluginConfigInheritanceUnit, ...]:
    """How this package's configuration merges across owner scopes.

    Owner-independent: the shape belongs to the package, so the answer does
    not depend on which scope is asking.
    """

    provider = self._plugin_config_providers_by_name.get(plugin_name)
    if provider is None and plugin_name in self.gateway_providers:
        provider = self._im_config_provider
    if provider is None:
        return ()
    return provider.inheritance_units()


def plugin_config_credential_fields(
    self: PluginRegistry,
    plugin_name: str,
) -> tuple[PluginConfigCredentialField, ...]:
    """Which of this package's configuration values no read gives back."""

    provider = self._plugin_config_providers_by_name.get(plugin_name)
    if provider is None and plugin_name in self.gateway_providers:
        provider = self._im_config_provider
    if provider is None:
        return ()
    return provider.credential_fields()


def register_im_config_provider(
    self: PluginRegistry,
    provider: RegisteredPluginConfigProvider,
    *,
    owner: str,
) -> None:
    if not owner:
        raise ValueError(
            "PluginRegistry.register_im_config_provider: owner must be non-empty"
        )
    existing = self._im_config_provider
    if existing is not None and existing != provider:
        raise ValueError(
            "PluginRegistry.register_im_config_provider: duplicate IM config provider"
        )
    self._im_config_provider = provider
    self._im_config_provider_owner = owner


def im_config_provider_owner(self: PluginRegistry) -> str:
    """Owner that declared itself the host-wide gateway config provider.

    The single plugin owning gateway/IM runtime-boundary config (registers
    via ``declare_runtime_config_surface``, duplicates rejected). The
    installer uses this to grant host-wide config to that owner without
    hardcoding a plugin name.
    """
    return self._im_config_provider_owner


def _owned_gateway_providers(self: PluginRegistry, owner: str) -> tuple[str, ...]:
    return tuple(
        name
        for name, stored_owner in self._gateway_provider_owners.items()
        if stored_owner == owner
    )


def list_owned_gateway_providers(self: PluginRegistry, owner: str) -> tuple[str, ...]:
    return self._owned_gateway_providers(owner)


def _ports_for_owner(self: PluginRegistry, owner: str) -> tuple[PluginPort, ...]:
    return tuple(self._ports_by_owner.get(owner, {}).values())


def list_plugin_ports_for_owner(
    self: PluginRegistry, owner: str
) -> tuple[PluginPort, ...]:
    return self._ports_for_owner(owner)


def list_plugin_hooks_for_owner(
    self: PluginRegistry, owner: str
) -> tuple[OwnedHookBinding, ...]:
    return self.hook_registry.bindings_for_owner(owner)


def list_plugin_port_names(self: PluginRegistry) -> tuple[str, ...]:
    port_names = {
        port.name
        for owner_ports in self._ports_by_owner.values()
        for port in owner_ports.values()
    }
    return tuple(sorted(port_names))


def _get_port(
    self: PluginRegistry,
    owner: str,
    port_name: str,
) -> PluginPort | None:
    return self._ports_by_owner.get(owner, {}).get(port_name)


def resolve_plugin_port(
    self: PluginRegistry,
    owner: str,
    port_name: str,
) -> PluginPort | None:
    return self._get_port(owner, port_name)


def _port_providers_for_owner(
    self: PluginRegistry,
    owner: str,
) -> tuple[PluginPortProvider, ...]:
    return tuple(self._port_providers_by_owner.get(owner, {}).values())


def _get_port_provider(
    self: PluginRegistry,
    owner: str,
    port_name: str,
) -> PluginPortProvider | None:
    return self._port_providers_by_owner.get(owner, {}).get(port_name)


def resolve_plugin_port_provider(
    self: PluginRegistry,
    owner: str,
    port_name: str,
) -> PluginPortProvider | None:
    return self._get_port_provider(owner, port_name)
