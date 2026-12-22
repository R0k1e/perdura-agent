"""Runtime plugin registration aggregate.

Host code is expected to depend on this registry/protocol surface rather than
on builtin plugin names or plugin-internal implementation modules. Stable
domain identifiers may still exist here, but host runtime behavior must be
driven by registrations owned by plugins.

Invariant: this registry stores owner-scoped plugin contributions only. It must
not hardcode concrete plugin behavior, and unregister_owner(...) must remain a
complete unload path for dynamic runtime reload at task scope or job scope.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_name import MessageName
from perdura.abi.notice.message_transform import (
    MessageGuideContribution,
)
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
from perdura.abi.plugin.declaration_document import PluginHandleClassSpec
from perdura.abi.plugin.delivery import DeliveryPolicy
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.hooks import Hook, HookPhase
from perdura.abi.plugin.implementation import PluginImplementationReference
from perdura.abi.plugin.links import LinkMap
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import (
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
from perdura.abi.plugin.runtime_settings import (
    BrowserRuntimeConfigReader,
    EffectiveMcpServer,
    McpEffectiveServersReader,
    PackageMcpServer,
    ToolRuntimeConfigServicePort,
)
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
    ToolClassSpec,
)
from perdura.abi.plugin.surfaces import PluginSurfaceSet
from perdura.abi.plugin.ui import (
    PluginUiRegistration,
    UiView,
)
from perdura.abi.tool.definition import Tool
from perdura.abi.tool.documentation_snapshot import (
    AbsentModule,
    ToolDocsSnapshot,
)
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.handle_ready import HandleIdentityKind
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.registration import ContractRegistry
from perdura.abi.tool.shape_documentation import ShapeDoc
from perdura.abi.tool.specification import (
    HandleSpec,
    ModuleTier,
    ToolSpec,
)
from perdura.abi.tool.taught_passage import (
    SkillTaughtPassages,
    TaughtPassage,
)
from perdura.app.plugin_host import (
    capability_binder,
    config_projection_binder,
    data_plane_binder,
    lifecycle_binder,
    package_binder,
    registration_lifecycle,
    registry_contracts,
    tool_contract_binder,
    tool_docs_binder,
)
from perdura.app.plugin_host.activation import (
    PluginActivationRuntimeContext,
)
from perdura.app.plugin_host.hooks import OwnedHookBinding, RuntimeHookRegistry
from perdura.app.plugin_host.product_assembly import ProductAssemblyKind
from perdura.app.plugin_host.provider_registry import (
    ProviderRegistry,
)
from perdura.app.plugin_host.status import (
    PluginDiagnostic,
)
from perdura.app.plugin_host.ui_registry import (
    UiContributionRegistry,
)
from perdura.kernel.context.resolution import ResolvedContext
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
    RegisteredMessageGuideContribution,
)
from perdura.primitive.identities import PluginName
from perdura.primitive.secret_input import SecretInput


@dataclass
class PluginRegistry:
    """Single write-side aggregate for plugin registrations.

    From the host perspective, each plugin is a closed implementation unit. The
    host may consume contracts registered here, but should not reach back into a
    builtin plugin package to make runtime decisions.

    Invariant: this registry is mechanism-only. It stores owner-scoped
    registrations and runtime selection metadata, but it must not embed
    concrete builtin behavior. Dynamic load/unload works by registering and
    unregistering owner contributions here rather than by branching on plugin
    names in host code.
    """

    # The tool modules this run does not declare, resolved once at the
    # composition root from what the Host can run. A withdrawn module
    # reaches no registration, and every passage that teaches it is dropped
    # from the docs snapshot.
    withdrawn_tool_modules: frozenset[str] = field(default_factory=frozenset)
    # Withdrawn modules a person can provide; the docs snapshot states each as
    # an unavailable module with its reason, and no callable is declared.
    absent_tool_modules: Mapping[str, AbsentModule] = field(default_factory=dict)
    hook_registry: RuntimeHookRegistry = field(default_factory=RuntimeHookRegistry)
    ui_registry: UiContributionRegistry = field(default_factory=UiContributionRegistry)
    provider_registry: ProviderRegistry = field(default_factory=ProviderRegistry)
    gateway_providers: dict[str, IMProviderSpec] = field(default_factory=dict)
    memory_providers: dict[str, MemoryRuntime] = field(default_factory=dict)
    _module_tool_classes: dict[str, list[ToolClassSpec]] = field(default_factory=dict)
    _module_handle_factories: dict[str, CallableBindingSpec] = field(
        default_factory=dict
    )
    _top_level_tool_classes: list[ToolClassSpec] = field(default_factory=list)
    _handle_classes: list[PluginHandleClassSpec] = field(default_factory=list)
    _handle_declaring_modules: dict[str, set[str]] = field(default_factory=dict)
    _tool_class_owners: dict[tuple[str, str, str], str] = field(default_factory=dict)
    _handle_class_owners: dict[tuple[str, str, str], str] = field(default_factory=dict)
    _handle_declarations_by_owner: dict[
        str, dict[str, tool_contract_binder._OwnedHandleDeclaration]
    ] = field(default_factory=dict)
    _memory_provider_owners: dict[str, str] = field(default_factory=dict)
    _module_handle_factory_owners: dict[str, str] = field(default_factory=dict)
    _gateway_provider_owners: dict[str, str] = field(default_factory=dict)
    _gateway_provider_declarers: dict[str, str] = field(default_factory=dict)
    _tool_result_source_names_by_owner: dict[str, PluginName] = field(
        default_factory=dict
    )
    _ports_by_owner: dict[str, dict[str, PluginPort]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _port_providers_by_owner: dict[str, dict[str, PluginPortProvider]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _port_bindings: dict[str, PluginPortBinding] = field(default_factory=dict)
    _plugin_config_providers_by_name: dict[str, RegisteredPluginConfigProvider] = field(
        default_factory=dict
    )
    _plugin_config_provider_owners: dict[str, str] = field(default_factory=dict)
    # Gateway platforms do not own a config provider: they declare a gateway
    # surface and share this single provider, resolved by platform name through
    # the gateway_providers table.
    _im_config_provider: RegisteredPluginConfigProvider | None = None
    _im_config_provider_owner: str = ""
    _config_projection_binder: config_projection_binder._ConfigProjectionBinder = field(
        default_factory=config_projection_binder._ConfigProjectionBinder
    )
    _plugin_lifecycle_binder: lifecycle_binder._PluginLifecycleBinder = field(
        default_factory=lifecycle_binder._PluginLifecycleBinder
    )
    _data_plane_binder: data_plane_binder._DataPlaneSurfaceBinder = field(
        default_factory=data_plane_binder._DataPlaneSurfaceBinder
    )
    _tool_spec_count: int = 0
    _handle_spec_count: int = 0
    _gateway_provider_count: int = 0
    _hook_count: int = 0
    _provider_spec_count: int = 0
    _memory_provider_count: int = 0
    _ui_contribution_count: int = 0
    _module_handle_factory_count: int = 0
    _port_count: int = 0
    _port_provider_count: int = 0
    _data_plane_spec_count: int = 0
    _plugin_packages_by_version: dict[
        str, dict[str, registry_contracts.PluginPackageRegistration]
    ] = field(default_factory=lambda: defaultdict(dict))
    _loaded_owners: set[str] = field(default_factory=set)
    _module_docs_by_owner: dict[str, dict[str, ModuleDocs]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _module_parents_by_owner: dict[str, dict[str, str]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _module_tiers_by_owner: dict[str, dict[str, ModuleTier | None]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _top_level_tool_doc_parents_by_owner: dict[str, dict[str, str]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _module_shape_docs_by_owner: dict[str, dict[str, tuple[ShapeDoc, ...]]] = field(
        default_factory=lambda: defaultdict(dict)
    )
    _top_level_tool_shape_docs_by_owner: dict[str, dict[str, tuple[ShapeDoc, ...]]] = (
        field(default_factory=lambda: defaultdict(dict))
    )
    _taught_passages_by_owner: dict[str, tuple[TaughtPassage, ...]] = field(
        default_factory=dict
    )
    _skill_taught_passages_by_owner: dict[str, dict[str, tuple[TaughtPassage, ...]]] = (
        field(default_factory=lambda: defaultdict(dict))
    )
    contract_registry: ContractRegistry = field(default_factory=ContractRegistry)
    handle_classes: HandleClassRegistry = field(default_factory=HandleClassRegistry)
    message_guide_registry: MessageGuideContributionRegistry = field(
        default_factory=MessageGuideContributionRegistry
    )
    _message_guide_instance_keys_by_owner: dict[str, PluginInstanceKey] = field(
        default_factory=dict
    )

    def register_message_guide_contribution(
        self,
        contribution: MessageGuideContribution,
        *,
        owner: str,
        instance_key: PluginInstanceKey | None = None,
    ) -> None:
        return package_binder.register_message_guide_contribution(
            self, contribution, owner=owner, instance_key=instance_key
        )

    def register_tool_result_source_name(self, *, owner: str, source_name: str) -> None:
        return package_binder.register_tool_result_source_name(
            self, owner=owner, source_name=source_name
        )

    def resolve_message_guide_contributions(
        self,
        target: MessageName,
        *,
        excluded_owners: frozenset[str] = frozenset(),
    ) -> tuple[RegisteredMessageGuideContribution, ...]:
        return package_binder.resolve_message_guide_contributions(
            self, target, excluded_owners=excluded_owners
        )

    def excluded_message_guide_owners(
        self, *, configuration: ResolvedContext
    ) -> frozenset[str]:
        return package_binder.excluded_message_guide_owners(
            self, configuration=configuration
        )

    def _is_message_guide_owner_effective(
        self, *, owner: str, configuration: ResolvedContext
    ) -> bool:
        return package_binder._is_message_guide_owner_effective(
            self, owner=owner, configuration=configuration
        )

    def _handle_visible_names(self, spec: HandleSpec) -> set[str]:
        return tool_contract_binder._handle_visible_names(self, spec)

    def register_tool_module(
        self,
        module_name: str,
        *,
        tools: tuple[type[Tool], ...],
        handles: tuple[type, ...] = (),
        owner: str = "",
    ) -> None:
        return tool_contract_binder.register_tool_module(
            self, module_name, tools=tools, handles=handles, owner=owner
        )

    def register_top_level_tools(
        self,
        *,
        tools: tuple[type[Tool], ...],
        handles: tuple[type, ...] = (),
        owner: str = "",
    ) -> None:
        return tool_contract_binder.register_top_level_tools(
            self, tools=tools, handles=handles, owner=owner
        )

    def validate_contract_references(self) -> None:
        return tool_contract_binder.validate_contract_references(self)

    def register_handle_class(
        self,
        handle_type: type,
        *,
        owner: str = "",
        declaring_module: str = "",
    ) -> None:
        return tool_contract_binder.register_handle_class(
            self, handle_type, owner=owner, declaring_module=declaring_module
        )

    def _register_tool_spec_if_missing(
        self,
        spec: ToolSpec,
        *,
        owner: str = "",
    ) -> bool:
        return tool_contract_binder._register_tool_spec_if_missing(
            self, spec, owner=owner
        )

    def _register_handle_spec_if_missing(
        self,
        spec: HandleSpec,
        *,
        owner: str = "",
    ) -> bool:
        return tool_contract_binder._register_handle_spec_if_missing(
            self, spec, owner=owner
        )

    def register_tool(
        self, tool_type: type[Tool], *, module: str, owner: str = ""
    ) -> None:
        return tool_contract_binder.register_tool(
            self, tool_type, module=module, owner=owner
        )

    def register_gateway(
        self,
        spec: IMProviderSpec,
        *,
        owner: str = "",
        declared_by: str,
    ) -> None:
        return capability_binder.register_gateway(
            self, spec, owner=owner, declared_by=declared_by
        )

    def require_gateway_spec(self, platform: str) -> IMProviderSpec:
        return capability_binder.require_gateway_spec(self, platform)

    def resolve_delivery_policy(self, provider: str) -> DeliveryPolicy:
        return capability_binder.resolve_delivery_policy(self, provider)

    def list_gateway_specs(self) -> tuple[IMProviderSpec, ...]:
        return capability_binder.list_gateway_specs(self)

    def list_catalog_provider_names(self) -> tuple[str, ...]:
        return capability_binder.list_catalog_provider_names(self)

    def list_provider_descriptors(self) -> tuple[ProviderDescriptor, ...]:
        return capability_binder.list_provider_descriptors(self)

    def resolve_provider_capability(
        self,
        provider_name: str,
    ) -> ProviderCapability | None:
        return capability_binder.resolve_provider_capability(self, provider_name)

    def provider_implementations(
        self, provider_name: str
    ) -> tuple[PluginImplementationReference[object], ...]:
        return capability_binder.provider_implementations(self, provider_name)

    def list_plugin_providers_for_owner(self, owner: str) -> tuple[ProviderSpec, ...]:
        return capability_binder.list_plugin_providers_for_owner(self, owner)

    def register_hook(
        self,
        phase: HookPhase,
        hook: Hook,
        *,
        tool_names: frozenset[str] = frozenset(),
        owner: str = "",
    ) -> None:
        return capability_binder.register_hook(
            self, phase, hook, tool_names=tool_names, owner=owner
        )

    def register_provider(
        self,
        spec: ProviderSpec,
        *,
        owner: str,
        scope: PluginContributionOwner,
    ) -> None:
        return capability_binder.register_provider(self, spec, owner=owner, scope=scope)

    def register_module_handle_factory(
        self,
        module_name: str,
        factory: CallableBindingSpec,
        *,
        owner: str = "",
    ) -> None:
        return tool_contract_binder.register_module_handle_factory(
            self, module_name, factory, owner=owner
        )

    def register_module_docs(
        self,
        module_name: str,
        docs: ModuleDocs,
        *,
        tier: ModuleTier | None,
        parent_module_name: str = "",
        owner: str = "",
    ) -> None:
        return tool_docs_binder.register_module_docs(
            self,
            module_name,
            docs,
            tier=tier,
            parent_module_name=parent_module_name,
            owner=owner,
        )

    def register_taught_passages(
        self,
        passages: tuple[TaughtPassage, ...],
        *,
        owner: str,
    ) -> None:
        return tool_docs_binder.register_taught_passages(self, passages, owner=owner)

    def register_skill_taught_passages(
        self,
        entries: tuple[SkillTaughtPassages, ...],
        *,
        owner: str,
    ) -> None:
        return tool_docs_binder.register_skill_taught_passages(
            self, entries, owner=owner
        )

    def taught_skill_body(
        self,
        *,
        owner: str,
        skill: str,
        body: str,
        snapshot: ToolDocsSnapshot | None = None,
    ) -> str:
        return tool_docs_binder.taught_skill_body(
            self, owner=owner, skill=skill, body=body, snapshot=snapshot
        )

    def register_top_level_tool_doc_parent(
        self,
        tool_name: str,
        parent_module_name: str,
        *,
        owner: str = "",
    ) -> None:
        return tool_docs_binder.register_top_level_tool_doc_parent(
            self, tool_name, parent_module_name, owner=owner
        )

    def register_module_shape_docs(
        self,
        module_name: str,
        shapes: tuple[ShapeDoc, ...],
        *,
        owner: str = "",
    ) -> None:
        return tool_docs_binder.register_module_shape_docs(
            self, module_name, shapes, owner=owner
        )

    def register_top_level_tool_shape_docs(
        self,
        tool_name: str,
        shapes: tuple[ShapeDoc, ...],
        *,
        owner: str = "",
    ) -> None:
        return tool_docs_binder.register_top_level_tool_shape_docs(
            self, tool_name, shapes, owner=owner
        )

    def register_memory(self, provider: MemoryRuntime, *, owner: str = "") -> None:
        return capability_binder.register_memory(self, provider, owner=owner)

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
        return capability_binder.register_ui(
            self,
            view,
            owner=owner,
            plugin_name=plugin_name,
            instance_key=instance_key,
            plugin_root=plugin_root,
            dashboard_debug_only=dashboard_debug_only,
        )

    def register_port(
        self,
        port: PluginPort,
        *,
        owner: str,
    ) -> None:
        return capability_binder.register_port(self, port, owner=owner)

    def list_plugin_ui_contributions(self) -> tuple[PluginUiRegistration, ...]:
        return capability_binder.list_plugin_ui_contributions(self)

    def register_plugin_port_binding(
        self,
        binding: PluginPortBinding,
    ) -> None:
        return capability_binder.register_plugin_port_binding(self, binding)

    def resolve_plugin_port_binding(
        self,
        binding_id: str,
    ) -> PluginPortBinding | None:
        return capability_binder.resolve_plugin_port_binding(self, binding_id)

    def register_port_provider(
        self,
        provider: PluginPortProvider,
        *,
        owner: str,
    ) -> None:
        return capability_binder.register_port_provider(self, provider, owner=owner)

    def register_data_plane_surface(
        self,
        declaration: DataPlaneSurfaceBinding,
        *,
        owner: str,
    ) -> None:
        return data_plane_binder.register_data_plane_surface(
            self, declaration, owner=owner
        )

    def list_data_plane_surface_declarations(
        self,
        owners: Collection[str] | None = None,
    ) -> tuple[OwnedDataPlaneSurfaceBinding, ...]:
        return data_plane_binder.list_data_plane_surface_declarations(self, owners)

    def register_plugin_config_provider(
        self,
        provider: RegisteredPluginConfigProvider,
        *,
        owner: str,
        plugin_name: str | None = None,
    ) -> None:
        return capability_binder.register_plugin_config_provider(
            self, provider, owner=owner, plugin_name=plugin_name
        )

    def plugin_config_provider_for_owner(
        self,
        plugin_name: str,
        owner: str,
    ) -> RegisteredPluginConfigProvider | None:
        return capability_binder.plugin_config_provider_for_owner(
            self, plugin_name, owner
        )

    def plugin_config_inheritance_units(
        self,
        plugin_name: str,
    ) -> tuple[PluginConfigInheritanceUnit, ...]:
        return capability_binder.plugin_config_inheritance_units(self, plugin_name)

    def plugin_config_credential_fields(
        self,
        plugin_name: str,
    ) -> tuple[PluginConfigCredentialField, ...]:
        return capability_binder.plugin_config_credential_fields(self, plugin_name)

    def register_im_config_provider(
        self,
        provider: RegisteredPluginConfigProvider,
        *,
        owner: str,
    ) -> None:
        return capability_binder.register_im_config_provider(
            self, provider, owner=owner
        )

    @property
    def im_config_provider_owner(self) -> str:
        return capability_binder.im_config_provider_owner(self)

    def register_browser_runtime_config_reader(
        self,
        reader: BrowserRuntimeConfigReader,
        *,
        owner: str,
    ) -> None:
        return config_projection_binder.register_browser_runtime_config_reader(
            self, reader, owner=owner
        )

    def read_browser_runtime_config(
        self,
        service: ToolRuntimeConfigServicePort,
    ) -> BrowserConfig:
        return config_projection_binder.read_browser_runtime_config(self, service)

    def register_mcp_effective_servers_reader(
        self,
        reader: McpEffectiveServersReader,
        *,
        owner: str,
    ) -> None:
        return config_projection_binder.register_mcp_effective_servers_reader(
            self, reader, owner=owner
        )

    def read_mcp_effective_servers(
        self,
        service: ToolRuntimeConfigServicePort,
        package_servers: tuple[PackageMcpServer, ...],
    ) -> tuple[EffectiveMcpServer, ...]:
        return config_projection_binder.read_mcp_effective_servers(
            self, service, package_servers
        )

    def register_shutdown_callback(
        self,
        callback: registry_contracts.PluginShutdownCallback,
        *,
        owner: str,
    ) -> None:
        return lifecycle_binder.register_shutdown_callback(self, callback, owner=owner)

    def register_activation_callback(
        self,
        callback: registry_contracts.PluginActivationCallbackFn,
        *,
        owner: str,
    ) -> None:
        return lifecycle_binder.register_activation_callback(
            self, callback, owner=owner
        )

    def record_plugin_package(
        self,
        registration: registry_contracts.PluginPackageRegistration,
    ) -> None:
        return package_binder.record_plugin_package(self, registration)

    def plugin_package(
        self,
        name: str,
        plugin_version: str,
    ) -> registry_contracts.PluginPackageRegistration | None:
        return package_binder.plugin_package(self, name, plugin_version)

    def resolve_system_plugin_instance(
        self,
        plugin_name: str,
    ) -> PluginInstanceKey | None:
        return package_binder.resolve_system_plugin_instance(self, plugin_name)

    def list_plugin_packages(
        self,
    ) -> tuple[registry_contracts.PluginPackageRegistration, ...]:
        return package_binder.list_plugin_packages(self)

    async def shutdown_owner(self, owner: str) -> tuple[PluginDiagnostic, ...]:
        return await lifecycle_binder.shutdown_owner(self, owner)

    async def activate_owner(
        self,
        owner: str,
        ctx: PluginActivationRuntimeContext,
    ) -> None:
        return await lifecycle_binder.activate_owner(self, owner, ctx)

    def mark_owner_loaded(self, owner: str) -> None:
        return package_binder.mark_owner_loaded(self, owner)

    def has_owner(self, owner: str) -> bool:
        return package_binder.has_owner(self, owner)

    def _active_product_plugin_name(
        self,
        *,
        kind: ProductAssemblyKind,
        selected_name: str,
    ) -> str:
        return package_binder._active_product_plugin_name(
            self, kind=kind, selected_name=selected_name
        )

    def resolve_product_runtime(
        self,
        *,
        kind: ProductAssemblyKind,
        selected_name: str,
    ) -> MemoryRuntime | None:
        return package_binder.resolve_product_runtime(
            self, kind=kind, selected_name=selected_name
        )

    def _product_assembly_entries(
        self,
        kind: ProductAssemblyKind,
    ) -> dict[str, MemoryRuntime]:
        return package_binder._product_assembly_entries(self, kind)

    def unregister_owner(self, owner: str) -> None:
        return registration_lifecycle.unregister_owner(self, owner)

    def loaded_owners_in_scope(self, scope_key: str) -> tuple[str, ...]:
        return package_binder.loaded_owners_in_scope(self, scope_key)

    def list_registered_tool_result_source_names(self) -> tuple[str, ...]:
        return tool_contract_binder.list_registered_tool_result_source_names(self)

    def resolve_callable_owner(self, callable_name: str) -> PluginName | None:
        return tool_contract_binder.resolve_callable_owner(self, callable_name)

    def resolve_visible_tool_result_owner(
        self, callable_name: str
    ) -> PluginName | None:
        return tool_contract_binder.resolve_visible_tool_result_owner(
            self, callable_name
        )

    def resolve_callable_documentation(
        self, callable_name: str
    ) -> tool_contract_binder.CallableDocumentation | None:
        return tool_contract_binder.resolve_callable_documentation(self, callable_name)

    def resolve_callable_result_authority(self, callable_name: str) -> MessageAuthority:
        return tool_contract_binder.resolve_callable_result_authority(
            self, callable_name
        )

    def resolve_native_handle_spec(self, kind: HandleIdentityKind) -> HandleSpec:
        return tool_contract_binder.resolve_native_handle_spec(self, kind)

    def resolve_produced_handle_spec(self, syscall_name: str) -> HandleSpec:
        return tool_contract_binder.resolve_produced_handle_spec(self, syscall_name)

    def resolve_syscall_availability(
        self, syscall_name: str, *, provider_owner: str | None = None
    ) -> tool_contract_binder.RegisteredCallableAvailability | None:
        return tool_contract_binder.resolve_syscall_availability(
            self, syscall_name, provider_owner=provider_owner
        )

    def syscall_availabilities(
        self, syscall_name: str
    ) -> tuple[tool_contract_binder.RegisteredCallableAvailability, ...]:
        return tool_contract_binder.syscall_availabilities(self, syscall_name)

    def resolve_syscall_secret_parameters(self, syscall_name: str) -> tuple[str, ...]:
        return tool_contract_binder.resolve_syscall_secret_parameters(
            self, syscall_name
        )

    def resolve_tool_secret_inputs(self, tool_name: str) -> tuple[SecretInput, ...]:
        return tool_contract_binder.resolve_tool_secret_inputs(self, tool_name)

    def _owned_gateway_providers(self, owner: str) -> tuple[str, ...]:
        return capability_binder._owned_gateway_providers(self, owner)

    def list_owned_gateway_providers(self, owner: str) -> tuple[str, ...]:
        return capability_binder.list_owned_gateway_providers(self, owner)

    def iter_tool_specs(self) -> tuple[ToolSpec, ...]:
        return tool_contract_binder.iter_tool_specs(self)

    def _owner_for_tool_class(self, declaration: ToolClassSpec) -> str:
        return tool_contract_binder._owner_for_tool_class(self, declaration)

    def _owner_for_handle_class(self, declaration: PluginHandleClassSpec) -> str:
        return tool_contract_binder._owner_for_handle_class(self, declaration)

    def visible_tool_specs(
        self, *, excluded_plugins: frozenset[str] = frozenset()
    ) -> tuple[ToolSpec, ...]:
        return tool_contract_binder.visible_tool_specs(
            self, excluded_plugins=excluded_plugins
        )

    def _iter_handle_specs(
        self, *, excluded_plugins: frozenset[str] = frozenset()
    ) -> tuple[HandleSpec, ...]:
        return tool_contract_binder._iter_handle_specs(
            self, excluded_plugins=excluded_plugins
        )

    def list_handle_specs(self) -> tuple[HandleSpec, ...]:
        return tool_contract_binder.list_handle_specs(self)

    def _validate_contract_registry(self) -> None:
        return tool_contract_binder._validate_contract_registry(self)

    def get_module_docs(self, module_name: str) -> ModuleDocs | None:
        return tool_docs_binder.get_module_docs(self, module_name)

    def build_context_tool_docs_snapshot(
        self,
        configuration: ResolvedContext,
    ) -> ToolDocsSnapshot:
        return tool_docs_binder.build_context_tool_docs_snapshot(self, configuration)

    def build_tool_docs_snapshot(
        self,
        *,
        excluded_plugins: frozenset[str] = frozenset(),
        tool_specs: tuple[ToolSpec, ...] | None = None,
        extra_withdrawn_modules: frozenset[str] = frozenset(),
    ) -> ToolDocsSnapshot:
        # Owner-filtered docs view. Module docs are owner-keyed (each module is
        # documented by exactly one owner), so excluding an owner drops its
        # modules. Tools/handles reuse the same owner authority.
        return tool_docs_binder.build_tool_docs_snapshot(
            self,
            excluded_plugins=excluded_plugins,
            tool_specs=tool_specs,
            extra_withdrawn_modules=extra_withdrawn_modules,
        )

    def build_module_specs_for(
        self,
        link_map: LinkMap,
    ) -> list[BuiltinModuleSpec]:
        return tool_contract_binder.build_module_specs_for(self, link_map)

    def build_top_level_tool_specs_for(
        self,
        link_map: LinkMap,
    ) -> list[dict[str, object]]:
        return tool_contract_binder.build_top_level_tool_specs_for(self, link_map)

    def build_module_specs(
        self,
        enabled_modules: set[str] | None = None,
        disabled_modules: set[str] | None = None,
    ) -> list[BuiltinModuleSpec]:
        return tool_contract_binder.build_module_specs(
            self, enabled_modules, disabled_modules
        )

    def build_handle_class_module_spec(self) -> BuiltinModuleSpec:
        return tool_contract_binder.build_handle_class_module_spec(self)

    def build_top_level_tool_specs(
        self,
        enabled_tools: set[str] | None = None,
        disabled_tools: set[str] | None = None,
    ) -> list[dict[str, object]]:
        return tool_contract_binder.build_top_level_tool_specs(
            self, enabled_tools, disabled_tools
        )

    def snapshot(self) -> registry_contracts.PluginRegistrationSnapshot:
        return registration_lifecycle.snapshot(self)

    def _provided_surfaces_since(
        self,
        before: registry_contracts.PluginRegistrationSnapshot,
    ) -> PluginSurfaceSet:
        return registration_lifecycle._provided_surfaces_since(self, before)

    def _ports_for_owner(self, owner: str) -> tuple[PluginPort, ...]:
        return capability_binder._ports_for_owner(self, owner)

    def list_plugin_ports_for_owner(self, owner: str) -> tuple[PluginPort, ...]:
        return capability_binder.list_plugin_ports_for_owner(self, owner)

    def list_plugin_hooks_for_owner(self, owner: str) -> tuple[OwnedHookBinding, ...]:
        return capability_binder.list_plugin_hooks_for_owner(self, owner)

    def list_plugin_tools_for_owner(self, owner: str) -> tuple[ToolSpec, ...]:
        return tool_contract_binder.list_plugin_tools_for_owner(self, owner)

    def list_plugin_handles_for_owner(self, owner: str) -> tuple[HandleSpec, ...]:
        return tool_contract_binder.list_plugin_handles_for_owner(self, owner)

    def list_plugin_port_names(self) -> tuple[str, ...]:
        return capability_binder.list_plugin_port_names(self)

    def _get_port(
        self,
        owner: str,
        port_name: str,
    ) -> PluginPort | None:
        return capability_binder._get_port(self, owner, port_name)

    def resolve_plugin_port(
        self,
        owner: str,
        port_name: str,
    ) -> PluginPort | None:
        return capability_binder.resolve_plugin_port(self, owner, port_name)

    def _port_providers_for_owner(
        self,
        owner: str,
    ) -> tuple[PluginPortProvider, ...]:
        return capability_binder._port_providers_for_owner(self, owner)

    def _get_port_provider(
        self,
        owner: str,
        port_name: str,
    ) -> PluginPortProvider | None:
        return capability_binder._get_port_provider(self, owner, port_name)

    def resolve_plugin_port_provider(
        self,
        owner: str,
        port_name: str,
    ) -> PluginPortProvider | None:
        return capability_binder.resolve_plugin_port_provider(self, owner, port_name)

    def _unregister_tool_classes(self, owner: str) -> None:
        return tool_contract_binder._unregister_tool_classes(self, owner)

    @staticmethod
    def _tool_class_key(
        declaration: ToolClassSpec | PluginHandleClassSpec,
    ) -> tuple[str, str, str]:
        return tool_contract_binder._tool_class_key(declaration)

    @staticmethod
    def _append_tool_class(
        classes: list[ToolClassSpec], declaration: ToolClassSpec
    ) -> None:
        return tool_contract_binder._append_tool_class(classes, declaration)

    @staticmethod
    def _append_handle_class(
        classes: list[PluginHandleClassSpec], declaration: PluginHandleClassSpec
    ) -> None:
        return tool_contract_binder._append_handle_class(classes, declaration)

    def discover_modules(self) -> dict[str, list[ToolClassSpec]]:
        return tool_contract_binder.discover_modules(self)

    def discover_top_level_tools(self) -> list[ToolClassSpec]:
        return tool_contract_binder.discover_top_level_tools(self)

    def iter_handle_classes(self) -> list[PluginHandleClassSpec]:
        return tool_contract_binder.iter_handle_classes(self)

    def get_handle_class(self, handle_type: str) -> type[BaseHandle]:
        return tool_contract_binder.get_handle_class(self, handle_type)

    def _registered_callable_leaf_names_for_owner(self, owner: str) -> set[str]:
        return tool_contract_binder._registered_callable_leaf_names_for_owner(
            self, owner
        )

    def register_handle_spec(
        self,
        declaration: PluginHandleClassSpec,
        *,
        owner: str = "",
        declaring_module: str = "",
    ) -> None:
        return tool_contract_binder.register_handle_spec(
            self, declaration, owner=owner, declaring_module=declaring_module
        )

    def register_tool_spec(
        self, declaration: ToolClassSpec, *, module: str, owner: str = ""
    ) -> None:
        return tool_contract_binder.register_tool_spec(
            self, declaration, module=module, owner=owner
        )


__all__ = ["PluginRegistry"]
