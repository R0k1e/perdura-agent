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
from collections.abc import Mapping
from dataclasses import dataclass, field

from perdura.abi.plugin.configuration import (
    RegisteredPluginConfigProvider,
)
from perdura.abi.plugin.declaration_document import PluginHandleClassSpec
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.ownership import (
    PluginInstanceKey,
)
from perdura.abi.plugin.port import (
    PluginPort,
    PluginPortBinding,
    PluginPortProvider,
)
from perdura.abi.plugin.sandbox_bindings import (
    CallableBindingSpec,
    ToolClassSpec,
)
from perdura.abi.tool.documentation_snapshot import (
    AbsentModule,
)
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.registration import ContractRegistry
from perdura.abi.tool.shape_documentation import ShapeDoc
from perdura.abi.tool.specification import (
    ModuleTier,
)
from perdura.abi.tool.taught_passage import (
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
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.app.plugin_host.provider_registry import (
    ProviderRegistry,
)
from perdura.app.plugin_host.ui_registry import (
    UiContributionRegistry,
)
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.messaging.presentation_registry import (
    MessageGuideContributionRegistry,
)
from perdura.primitive.identities import PluginName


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

    register_message_guide_contribution = (
        package_binder.register_message_guide_contribution
    )
    register_tool_result_source_name = package_binder.register_tool_result_source_name
    register_tool_module = tool_contract_binder.register_tool_module
    register_top_level_tools = tool_contract_binder.register_top_level_tools
    validate_contract_references = tool_contract_binder.validate_contract_references
    register_handle_class = tool_contract_binder.register_handle_class
    register_tool = tool_contract_binder.register_tool
    register_gateway = capability_binder.register_gateway
    require_gateway_spec = capability_binder.require_gateway_spec
    resolve_delivery_policy = capability_binder.resolve_delivery_policy
    list_gateway_specs = capability_binder.list_gateway_specs
    list_catalog_provider_names = capability_binder.list_catalog_provider_names
    list_provider_descriptors = capability_binder.list_provider_descriptors
    resolve_provider_capability = capability_binder.resolve_provider_capability
    list_plugin_providers_for_owner = capability_binder.list_plugin_providers_for_owner
    register_hook = capability_binder.register_hook
    register_provider = capability_binder.register_provider
    register_module_handle_factory = tool_contract_binder.register_module_handle_factory
    register_module_docs = tool_docs_binder.register_module_docs
    register_taught_passages = tool_docs_binder.register_taught_passages
    register_skill_taught_passages = tool_docs_binder.register_skill_taught_passages
    taught_skill_body = tool_docs_binder.taught_skill_body
    register_top_level_tool_doc_parent = (
        tool_docs_binder.register_top_level_tool_doc_parent
    )
    register_module_shape_docs = tool_docs_binder.register_module_shape_docs
    register_top_level_tool_shape_docs = (
        tool_docs_binder.register_top_level_tool_shape_docs
    )
    register_memory = capability_binder.register_memory
    register_ui = capability_binder.register_ui
    register_port = capability_binder.register_port
    list_plugin_ui_contributions = capability_binder.list_plugin_ui_contributions
    register_plugin_port_binding = capability_binder.register_plugin_port_binding
    resolve_plugin_port_binding = capability_binder.resolve_plugin_port_binding
    register_port_provider = capability_binder.register_port_provider
    register_data_plane_surface = data_plane_binder.register_data_plane_surface
    list_data_plane_surface_declarations = (
        data_plane_binder.list_data_plane_surface_declarations
    )
    register_plugin_config_provider = capability_binder.register_plugin_config_provider
    plugin_config_provider_for_owner = (
        capability_binder.plugin_config_provider_for_owner
    )
    plugin_config_inheritance_units = capability_binder.plugin_config_inheritance_units
    plugin_config_credential_fields = capability_binder.plugin_config_credential_fields
    register_im_config_provider = capability_binder.register_im_config_provider
    register_browser_runtime_config_reader = (
        config_projection_binder.register_browser_runtime_config_reader
    )
    read_browser_runtime_config = config_projection_binder.read_browser_runtime_config
    register_mcp_effective_servers_reader = (
        config_projection_binder.register_mcp_effective_servers_reader
    )
    read_mcp_effective_servers = config_projection_binder.read_mcp_effective_servers
    register_shutdown_callback = lifecycle_binder.register_shutdown_callback
    register_activation_callback = lifecycle_binder.register_activation_callback
    record_plugin_package = package_binder.record_plugin_package
    plugin_package = package_binder.plugin_package
    resolve_system_plugin_instance = package_binder.resolve_system_plugin_instance
    list_plugin_packages = package_binder.list_plugin_packages
    shutdown_owner = lifecycle_binder.shutdown_owner
    activate_owner = lifecycle_binder.activate_owner
    mark_owner_loaded = package_binder.mark_owner_loaded
    has_owner = package_binder.has_owner
    resolve_product_runtime = package_binder.resolve_product_runtime
    unregister_owner = registration_lifecycle.unregister_owner
    loaded_owners_in_scope = package_binder.loaded_owners_in_scope
    resolve_callable_owner = tool_contract_binder.resolve_callable_owner
    resolve_visible_tool_result_owner = (
        tool_contract_binder.resolve_visible_tool_result_owner
    )
    resolve_callable_documentation = tool_contract_binder.resolve_callable_documentation
    resolve_callable_result_authority = (
        tool_contract_binder.resolve_callable_result_authority
    )
    resolve_native_handle_spec = tool_contract_binder.resolve_native_handle_spec
    resolve_produced_handle_spec = tool_contract_binder.resolve_produced_handle_spec
    resolve_syscall_availability = tool_contract_binder.resolve_syscall_availability
    resolve_syscall_secret_parameters = (
        tool_contract_binder.resolve_syscall_secret_parameters
    )
    resolve_tool_secret_inputs = tool_contract_binder.resolve_tool_secret_inputs
    list_owned_gateway_providers = capability_binder.list_owned_gateway_providers
    iter_tool_specs = tool_contract_binder.iter_tool_specs
    visible_tool_specs = tool_contract_binder.visible_tool_specs
    _iter_handle_specs = tool_contract_binder._iter_handle_specs
    list_handle_specs = tool_contract_binder.list_handle_specs
    get_module_docs = tool_docs_binder.get_module_docs
    build_context_tool_docs_snapshot = tool_docs_binder.build_context_tool_docs_snapshot
    build_tool_docs_snapshot = tool_docs_binder.build_tool_docs_snapshot
    build_module_specs_for = tool_contract_binder.build_module_specs_for
    build_top_level_tool_specs_for = tool_contract_binder.build_top_level_tool_specs_for
    build_module_specs = tool_contract_binder.build_module_specs
    build_handle_class_module_spec = tool_contract_binder.build_handle_class_module_spec
    build_top_level_tool_specs = tool_contract_binder.build_top_level_tool_specs
    snapshot = registration_lifecycle.snapshot
    _provided_surfaces_since = registration_lifecycle._provided_surfaces_since
    list_plugin_ports_for_owner = capability_binder.list_plugin_ports_for_owner
    list_plugin_hooks_for_owner = capability_binder.list_plugin_hooks_for_owner
    list_plugin_tools_for_owner = tool_contract_binder.list_plugin_tools_for_owner
    list_plugin_handles_for_owner = tool_contract_binder.list_plugin_handles_for_owner
    list_plugin_port_names = capability_binder.list_plugin_port_names
    resolve_plugin_port = capability_binder.resolve_plugin_port
    resolve_plugin_port_provider = capability_binder.resolve_plugin_port_provider
    _unregister_tool_classes = tool_contract_binder._unregister_tool_classes
    discover_modules = tool_contract_binder.discover_modules
    discover_top_level_tools = tool_contract_binder.discover_top_level_tools
    iter_handle_classes = tool_contract_binder.iter_handle_classes
    get_handle_class = tool_contract_binder.get_handle_class
    register_handle_spec = tool_contract_binder.register_handle_spec
    register_tool_spec = tool_contract_binder.register_tool_spec
    syscall_availabilities = tool_contract_binder.syscall_availabilities


__all__ = ["PluginRegistry"]
