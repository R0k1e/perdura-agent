"""What every loaded Plugin contributed to one Host, by the owner that holds it.

The Host reads Plugins through this registry and never branches on a builtin
Plugin name. Releasing an owner drops its record, so a reload or a Context
close leaves nothing behind.
"""

from __future__ import annotations

import inspect
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path

from perdura.abi.plugin.browser import BrowserConfig
from perdura.abi.plugin.configuration import (
    PluginConfigCredentialField,
    PluginConfigInheritanceUnit,
    RegisteredPluginConfigProvider,
)
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneSurfaceBinding,
    OwnedDataPlaneSurfaceBinding,
)
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import (
    INSTANCE_CONFIGURATION_CHAIN,
    OwnerScopeKind,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortBinding,
    PluginPortProvider,
)
from perdura.abi.plugin.provider import ProviderCapability, ProviderDescriptor
from perdura.abi.plugin.runtime_settings import (
    BrowserRuntimeConfigReader,
    EffectiveMcpServer,
    McpEffectiveServersReader,
    PackageMcpServer,
    RuntimeConfigSecretBindingMetadataPort,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.security import NamedSecretBindings
from perdura.abi.plugin.ui import PluginUiRegistration, UiView
from perdura.app.plugin_host import tool_docs_binder
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.app.plugin_host.operation_names import declared_operation_names
from perdura.app.plugin_host.provider_registry import ProviderRegistry
from perdura.app.plugin_host.registry_contracts import (
    PluginPackageRegistration,
    PluginShutdownCallback,
)
from perdura.app.plugin_host.runtime_config_binding import (
    PluginRuntimeConfigBinding,
)
from perdura.app.plugin_host.status import PluginDiagnostic, PluginLoadPhase
from perdura.app.plugin_host.tool_surfaces import ToolSurfaceRegistry
from perdura.app.plugin_host.version_order import version_sort_key
from perdura.primitive.identities import PluginName


@dataclass
class _Contributions:
    """What one owner contributed beside its tool surfaces, hooks and providers."""

    loaded: bool = False
    packages: dict[str, PluginPackageRegistration] = field(default_factory=dict)
    ports: dict[str, PluginPort] = field(default_factory=dict)
    port_providers: dict[str, PluginPortProvider] = field(default_factory=dict)
    config_providers: dict[str, RegisteredPluginConfigProvider] = field(
        default_factory=dict
    )
    ui: PluginUiRegistration | None = None
    im_config_provider: RegisteredPluginConfigProvider | None = None
    browser_config_reader: BrowserRuntimeConfigReader | None = None
    mcp_servers_reader: McpEffectiveServersReader | None = None
    shutdown_callbacks: list[PluginShutdownCallback] = field(default_factory=list)


@dataclass(frozen=True)
class _Gateway:
    owner: str
    declared_by: str


@dataclass
class PluginRegistry(ToolSurfaceRegistry):
    """The one write side for Plugin registrations of a Host or a Context view."""

    hook_registry: RuntimeHookRegistry = field(default_factory=RuntimeHookRegistry)
    provider_registry: ProviderRegistry = field(default_factory=ProviderRegistry)
    gateway_providers: dict[str, IMProviderSpec] = field(default_factory=dict)
    # Keyed by the registering owner.
    memory_providers: dict[str, MemoryRuntime] = field(default_factory=dict)
    _contributions: dict[str, _Contributions] = field(default_factory=dict)
    _gateways: dict[str, _Gateway] = field(default_factory=dict)
    # Registration order is reading order: the Host registers its own
    # contributions first, so AGENTS.md and the Memory index keep their places.
    _data_plane: list[OwnedDataPlaneSurfaceBinding] = field(default_factory=list)
    _port_bindings: dict[str, PluginPortBinding] = field(default_factory=dict)

    context_tool_docs = tool_docs_binder.context_tool_docs
    context_tool_selection = tool_docs_binder.context_tool_selection
    build_tool_docs_snapshot = tool_docs_binder.build_tool_docs_snapshot
    taught_skill_body = tool_docs_binder.taught_skill_body

    def _of(self, owner: str) -> _Contributions:
        if not owner.strip():
            raise ValueError("A Plugin registration requires an owner")
        return self._contributions.setdefault(owner, _Contributions())

    def unregister_owner(self, owner: str) -> None:
        self._contributions.pop(owner, None)
        self.memory_providers.pop(owner, None)
        self._data_plane = [item for item in self._data_plane if item.owner != owner]
        for platform, gateway in tuple(self._gateways.items()):
            if gateway.owner == owner:
                self._gateways.pop(platform)
                self.gateway_providers.pop(platform, None)
        self.release_tool_surfaces(owner)
        self.hook_registry.unregister_owner(owner)
        self.provider_registry.release_owner(owner)

    # Packages and loaded owners

    def register_tool_result_source_name(self, *, owner: str, source_name: str) -> None:
        """Bind a scoped registration owner to its package-declared Message source."""

        name = PluginName(source_name.strip())
        if not owner.strip() or not name:
            raise ValueError("A tool result source needs an owner and a package name")
        existing = self._tool_result_source_names_by_owner.setdefault(owner, name)
        if existing != name:
            raise ValueError(
                "An owner has a conflicting package name; "
                f"owner={owner!r} existing={existing!r} received={name!r}"
            )

    def record_plugin_package(self, registration: PluginPackageRegistration) -> None:
        """Hold one loaded package of this Host; a second, different one is refused."""

        name = registration.manifest.name
        version = registration.manifest.version
        existing = self._of(name).packages.setdefault(version, registration)
        if (
            existing.identity() != registration.identity()
            or existing.provided_surfaces != registration.provided_surfaces
            or existing.validation_diagnostics != registration.validation_diagnostics
        ):
            raise ValueError(
                "PluginRegistry.record_plugin_package conflicting package; "
                f"name={name!r} version={version!r} "
                f"existing_root={str(existing.root)!r} "
                f"received_root={str(registration.root)!r}"
            )

    def plugin_package(
        self, name: str, plugin_version: str
    ) -> PluginPackageRegistration | None:
        held = self._contributions.get(name)
        return None if held is None else held.packages.get(plugin_version)

    def list_plugin_packages(self) -> tuple[PluginPackageRegistration, ...]:
        return tuple(
            registration
            for _, held in sorted(self._contributions.items())
            for _, registration in sorted(
                held.packages.items(), key=lambda entry: version_sort_key(entry[0])
            )
        )

    def operation_names(self) -> frozenset[str]:
        """Every operation the packages this Host ships declare, withdrawn or not."""

        return frozenset(
            name
            for registration in self.list_plugin_packages()
            if registration.declarations is not None
            for name in declared_operation_names(registration.declarations)
        )

    def resolve_system_plugin_instance(
        self, plugin_name: str
    ) -> PluginInstanceKey | None:
        held = self._contributions.get(plugin_name)
        if held is None or not held.loaded or len(held.packages) != 1:
            return None
        (version,) = held.packages
        return PluginInstanceKey(
            owner_kind=OwnerScopeKind.INSTANCE,
            owner_id="system",
            name=plugin_name,
            plugin_version=str(version),
        )

    def mark_owner_loaded(self, owner: str) -> None:
        self._of(owner).loaded = True

    def has_owner(self, owner: str) -> bool:
        held = self._contributions.get(owner)
        return held is not None and held.loaded

    def loaded_owners_in_scope(self, scope_key: str) -> tuple[str, ...]:
        """Every loaded registration owner holding this Plugin's slot at one scope."""

        return tuple(
            sorted(
                owner
                for owner, held in self._contributions.items()
                if held.loaded and owner.startswith(f"{scope_key}:")
            )
        )

    def register_shutdown_callback(
        self, callback: PluginShutdownCallback, *, owner: str
    ) -> None:
        self._of(owner).shutdown_callbacks.append(callback)

    async def shutdown_owner(self, owner: str) -> tuple[PluginDiagnostic, ...]:
        """Run each shutdown callback once; one that fails does not stop the others."""

        held = self._contributions.get(owner)
        if held is None:
            return ()
        callbacks, held.shutdown_callbacks = held.shutdown_callbacks, []
        diagnostics: list[PluginDiagnostic] = []
        for callback_idx, callback in enumerate(callbacks):
            try:
                result = callback()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                diagnostics.append(
                    PluginDiagnostic(
                        phase=PluginLoadPhase.SHUTDOWN,
                        exception_type=type(exc).__name__,
                        message=(
                            "PluginRegistry.shutdown_owner: "
                            f"shutdown callback failed owner={owner!r} "
                            f"callback_idx={callback_idx} "
                            f"with {type(exc).__name__}: {exc}"
                        ),
                    )
                )
        return tuple(diagnostics)

    # Gateways and model providers

    def register_gateway(
        self, spec: IMProviderSpec, *, owner: str = "", declared_by: str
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
        existing = self._gateways.get(spec.platform)
        if existing is None:
            self._gateways[spec.platform] = _Gateway(owner, declared_by)
            self.gateway_providers[spec.platform] = spec
        elif existing.declared_by != declared_by:
            raise ValueError(
                "PluginRegistry.register_gateway duplicate gateway "
                f"{spec.platform!r}; declared_by={declared_by!r} "
                f"already_declared_by={existing.declared_by!r}"
            )

    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        spec = self.gateway_providers.get(platform)
        if spec is None:
            raise ValueError(f"im.profile.start: unknown platform {platform!r}")
        return spec

    def resolve_delivery_policy(self, provider: str) -> DeliveryPolicy:
        return self.require_gateway_spec(provider).delivery_policy

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return tuple(spec for _, spec in sorted(self.gateway_providers.items()))

    def list_provider_descriptors(self) -> tuple[ProviderDescriptor, ...]:
        return self.provider_registry.list_provider_descriptors(
            chain=INSTANCE_CONFIGURATION_CHAIN
        )

    def resolve_provider_capability(
        self, provider_name: str
    ) -> ProviderCapability | None:
        return self.provider_registry.resolve_capability(
            provider_name, chain=INSTANCE_CONFIGURATION_CHAIN
        )

    # Memory, UI, ports and the data plane

    def register_memory(self, provider: MemoryRuntime, *, owner: str) -> None:
        """Admit the one Memory runtime of this Host.

        The same provider registering once per owner scope is that one runtime,
        not a second surface.
        """

        for name, registered in self.memory_providers.items():
            if name == owner or registered.name != provider.name:
                raise ValueError(
                    "PluginRegistry.register_memory: an instance admits exactly "
                    f"one memory surface; registered={name!r} "
                    f"registered_provider={registered.name!r} "
                    f"rejected={owner!r} rejected_provider={provider.name!r}"
                )
        self.memory_providers[owner] = provider

    def register_ui(
        self,
        view: UiView,
        *,
        owner: str,
        plugin_name: str,
        instance_key: PluginInstanceKey | None = None,
        plugin_root: Path | None = None,
        dashboard_debug_only: bool = False,
    ) -> None:
        held = self._of(owner)
        if held.ui is not None:
            raise ValueError(
                "PluginRegistry.register_ui: duplicate scoped ui id "
                f"plugin_name={plugin_name!r}"
            )
        held.ui = PluginUiRegistration(
            plugin_name=plugin_name,
            view=view,
            instance_key=instance_key,
            plugin_root=plugin_root,
            dashboard_debug_only=dashboard_debug_only,
        )

    def list_plugin_ui_contributions(self) -> tuple[PluginUiRegistration, ...]:
        return tuple(
            held.ui for held in self._contributions.values() if held.ui is not None
        )

    def register_port(self, port: PluginPort, *, owner: str) -> None:
        ports = self._of(owner).ports
        if port.name in ports:
            raise ValueError(
                "PluginRegistry.register_port: duplicate port name "
                f"owner={owner!r} name={port.name!r}"
            )
        ports[port.name] = port

    def register_port_provider(
        self, provider: PluginPortProvider, *, owner: str
    ) -> None:
        held = self._of(owner)
        if provider.port_name not in held.ports:
            raise ValueError(
                "PluginRegistry.register_port_provider: provider port is not registered "
                f"owner={owner!r} port_name={provider.port_name!r}"
            )
        if held.port_providers.setdefault(provider.port_name, provider) != provider:
            raise ValueError(
                "PluginRegistry.register_port_provider: duplicate provider "
                f"owner={owner!r} port_name={provider.port_name!r}"
            )

    def list_plugin_ports_for_owner(self, owner: str) -> tuple[PluginPort, ...]:
        held = self._contributions.get(owner)
        return () if held is None else tuple(held.ports.values())

    def resolve_plugin_port(self, owner: str, port_name: str) -> PluginPort | None:
        held = self._contributions.get(owner)
        return None if held is None else held.ports.get(port_name)

    def resolve_plugin_port_provider(
        self, owner: str, port_name: str
    ) -> PluginPortProvider | None:
        held = self._contributions.get(owner)
        return None if held is None else held.port_providers.get(port_name)

    def register_plugin_port_binding(self, binding: PluginPortBinding) -> None:
        self._port_bindings[binding.binding_id] = binding

    def resolve_plugin_port_binding(self, binding_id: str) -> PluginPortBinding | None:
        return self._port_bindings.get(binding_id)

    def register_data_plane_surface(
        self, declaration: DataPlaneSurfaceBinding, *, owner: str
    ) -> None:
        if not owner:
            raise ValueError("A data plane surface requires an owner")
        self._data_plane.append(
            OwnedDataPlaneSurfaceBinding(owner=owner, declaration=declaration)
        )

    def list_data_plane_surface_declarations(
        self, owners: Collection[str] | None = None
    ) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
        return tuple(
            item for item in self._data_plane if owners is None or item.owner in owners
        )

    # Configuration

    def register_plugin_config_provider(
        self,
        provider: RegisteredPluginConfigProvider,
        *,
        owner: str,
        plugin_name: str | None = None,
    ) -> None:
        held = self._of(owner)
        target = (plugin_name or owner).strip()
        existing = self._config_provider(target)
        if existing is not None and existing != provider:
            raise ValueError(
                "PluginRegistry.register_plugin_config_provider: duplicate provider "
                f"plugin_name={target!r}"
            )
        held.config_providers[target] = provider

    def _config_provider(
        self, plugin_name: str
    ) -> RegisteredPluginConfigProvider | None:
        return next(
            (
                held.config_providers[plugin_name]
                for held in self._contributions.values()
                if plugin_name in held.config_providers
            ),
            None,
        )

    def register_im_config_provider(
        self, provider: RegisteredPluginConfigProvider, *, owner: str
    ) -> None:
        """Hold the one configuration provider every gateway platform shares."""

        _require_single(self._im_config_provider(), provider, owner=owner)
        self._of(owner).im_config_provider = provider

    def _im_config_provider(self) -> RegisteredPluginConfigProvider | None:
        return next(
            (
                held.im_config_provider
                for held in self._contributions.values()
                if held.im_config_provider is not None
            ),
            None,
        )

    def plugin_config_provider_for_owner(
        self, plugin_name: str, owner: str
    ) -> RegisteredPluginConfigProvider | None:
        held = self._contributions.get(owner)
        provider = None if held is None else held.config_providers.get(plugin_name)
        # A gateway platform's editor is registered once, by the package that
        # declares the host-wide surface, and applies to every platform it
        # covers at every scope.
        if provider is None and plugin_name in self.gateway_providers:
            return self._im_config_provider()
        return provider

    def _package_config_provider(
        self, plugin_name: str
    ) -> RegisteredPluginConfigProvider | None:
        provider = self._config_provider(plugin_name)
        if provider is None and plugin_name in self.gateway_providers:
            return self._im_config_provider()
        return provider

    def plugin_config_inheritance_units(
        self, plugin_name: str
    ) -> tuple[PluginConfigInheritanceUnit, ...]:
        """How this package's configuration merges across owner scopes.

        Owner-independent: the shape belongs to the package, so the answer does
        not depend on which scope is asking.
        """

        provider = self._package_config_provider(plugin_name)
        return () if provider is None else provider.inheritance_units()

    def plugin_config_credential_fields(
        self, plugin_name: str
    ) -> tuple[PluginConfigCredentialField, ...]:
        """Which of this package's configuration values no read gives back."""

        provider = self._package_config_provider(plugin_name)
        return () if provider is None else provider.credential_fields()

    def register_browser_runtime_config_reader(
        self, reader: BrowserRuntimeConfigReader, *, owner: str
    ) -> None:
        for held in self._contributions.values():
            _require_single(held.browser_config_reader, reader, owner=owner)
        self._of(owner).browser_config_reader = reader

    def read_browser_runtime_config(
        self, service: ToolRuntimeConfigServicePort
    ) -> BrowserConfig:
        for owner, held in self._contributions.items():
            if held.browser_config_reader is not None:
                return held.browser_config_reader(_bound(service, owner))
        return BrowserConfig()

    def register_mcp_effective_servers_reader(
        self, reader: McpEffectiveServersReader, *, owner: str
    ) -> None:
        for held in self._contributions.values():
            _require_single(held.mcp_servers_reader, reader, owner=owner)
        self._of(owner).mcp_servers_reader = reader

    def read_mcp_effective_servers(
        self,
        service: ToolRuntimeConfigServicePort,
        package_servers: tuple[PackageMcpServer, ...],
    ) -> tuple[EffectiveMcpServer, ...]:
        for owner, held in self._contributions.items():
            if held.mcp_servers_reader is None:
                continue
            bound = _bound(service, owner)
            if not isinstance(bound, RuntimeConfigSecretBindingMetadataPort):
                raise TypeError(
                    "MCP metadata requires actual secret binding provenance"
                )
            return held.mcp_servers_reader(
                bound,
                package_servers,
                secret_bindings=NamedSecretBindings(bound.read_secret_bindings()),
            )
        return ()


def _require_single(existing: object, declared: object, *, owner: str) -> None:
    """Refuse a second, different contribution to a slot the Host has once."""

    if existing is not None and existing != declared:
        raise ValueError(
            "PluginRegistry: duplicate contribution to a single slot; "
            f"owner={owner!r} contribution={type(declared).__name__}"
        )


def _bound(
    service: ToolRuntimeConfigServicePort, owner: str
) -> ToolRuntimeConfigServicePort:
    """The configuration service bound to the owner whose reader runs."""

    if isinstance(service, PluginRuntimeConfigBinding):
        return service
    return PluginRuntimeConfigBinding(service, owner)


__all__ = ["PluginRegistry"]
