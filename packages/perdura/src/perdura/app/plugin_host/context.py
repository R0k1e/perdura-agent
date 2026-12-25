"""Materialize admitted Plugin declarations into Host-owned registries.

Runtime capabilities live on the separate contexts passed to demanded factories.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from types import ModuleType

from perdura.abi.notice.message_transform import MessageGuideContribution
from perdura.abi.plugin.configuration import RegisteredPluginConfigProvider
from perdura.abi.plugin.context import (
    PluginSecretService,
    PluginShellRuntime,
)
from perdura.abi.plugin.data_plane_binding import (
    DataPlaneProviderBinding,
    DataPlaneSurfaceBinding,
)
from perdura.abi.plugin.declaration_document import (
    PluginDeclarationDocument,
    PluginToolSurfaceDocument,
)
from perdura.abi.plugin.declarations import (
    PluginUiSurfaceDeclaration,
)
from perdura.abi.plugin.gateway import IMProviderSpec
from perdura.abi.plugin.hooks import Hook
from perdura.abi.plugin.host_egress import HostConfiguredEgressFactory
from perdura.abi.plugin.host_ports import (
    PluginKernelOpRegistrar,
)
from perdura.abi.plugin.mcp_oauth import McpSignIn
from perdura.abi.plugin.memory_provider import MemoryRuntime
from perdura.abi.plugin.module_reference import (
    PluginCallableReference,
    PluginModulePackage,
)
from perdura.abi.plugin.ownership import (
    INSTANCE_CONTRIBUTION_OWNER,
    PluginContributionOwner,
    PluginInstanceKey,
)
from perdura.abi.plugin.port import (
    PluginPortHandler,
    PluginPortProvider,
    validate_ui_port_references,
)
from perdura.abi.plugin.provider import ProviderSpec
from perdura.abi.plugin.security import ContextSecretResolverFactory
from perdura.abi.plugin.surfaces import PluginSurface, PluginSurfaceSet
from perdura.abi.plugin.ui import UiView
from perdura.abi.tool.specification import HandleSpec
from perdura.abi.tool.taught_passage import require_passages_occur
from perdura.app.plugin_host.deferred_bindings import (
    DeferredBrowserReader,
    DeferredConfigProvider,
    DeferredContent,
    DeferredGuide,
    DeferredHook,
    DeferredMcpReader,
    DeferredMemory,
    DeferredPort,
    DeferredRuntime,
    deferred_registrar,
    gateway_spec,
    provider_spec,
)
from perdura.app.plugin_host.implementation import PluginImplementations
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.app.plugin_host.registry_contracts import PluginRegistrationSnapshot
from perdura.app.plugin_host.runtime_context import PluginRuntimeContext
from perdura.kernel.agent.llm_registry import LLMRegistryPort
from perdura.kernel.agent.plugin_driver_registry import PluginDriverRegistry


def _declared_texts(
    declaration: PluginToolSurfaceDocument,
) -> Iterator[str]:
    """Every Agent-facing text one tool-surface declaration carries."""

    for module_docs in declaration.module_docs:
        yield module_docs.docs.prompt_summary
        yield module_docs.docs.info_doc
    shape_groups = (
        *(entry.shapes for entry in declaration.module_shape_docs),
        *(entry.shapes for entry in declaration.top_level_shape_docs),
    )
    for shapes in shape_groups:
        for shape in shapes:
            yield shape.summary
            yield from (shape_field.description for shape_field in shape.fields)
    for tool_type in declaration.tools:
        contract = tool_type.contract
        yield contract.description
        yield contract.signature
    for handle_type in declaration.handles:
        contract = getattr(handle_type, "contract", None)
        if isinstance(contract, HandleSpec):
            yield contract.description
            for method in contract.methods:
                yield method.description
                yield method.signature
            yield from (
                description for _key, description in contract.state.field_descriptions
            )


class PluginContext:
    """Install one admitted Plugin document into owner-scoped Host registries.

    Package code receives the separate declarations-only admission collector or
    its factory's runtime capabilities; neither receives this materializer.
    """

    def __init__(
        self,
        *,
        plugin_name: str,
        instance_key: PluginInstanceKey | None = None,
        registry: PluginRegistry | None = None,
        driver_registry: PluginDriverRegistry | None = None,
        secrets: PluginSecretService | None = None,
        egress: HostConfiguredEgressFactory | None = None,
        llm_registry: LLMRegistryPort | None = None,
        shell_runtime: PluginShellRuntime | None = None,
        context_secret_resolver_factory: ContextSecretResolverFactory | None = None,
        mcp_sign_in: McpSignIn | None = None,
        allowed_surfaces: PluginSurfaceSet | None = None,
    ) -> None:
        self.plugin_name = plugin_name
        self.instance_key = instance_key
        self._registry = registry or PluginRegistry()
        self._driver_registry = driver_registry
        self._secrets = secrets
        self._egress = egress
        self._llm_registry = llm_registry
        self._shell_runtime = shell_runtime
        self._context_secret_resolver_factory = context_secret_resolver_factory
        self._mcp_sign_in = mcp_sign_in
        self._allowed_surfaces = allowed_surfaces

    @property
    def _registration_owner(self) -> str:
        instance_key = self.instance_key
        return self.plugin_name if instance_key is None else instance_key.registry_key

    @property
    def _contribution_scope(self) -> PluginContributionOwner:
        instance_key = self.instance_key
        if instance_key is None:
            return INSTANCE_CONTRIBUTION_OWNER
        return instance_key.contribution_owner

    def configured(self, name: str) -> bool:
        """Check required package configuration through the Host secret service."""
        secrets = self._secrets
        if secrets is None:
            raise RuntimeError(
                "Plugin required configuration needs the Host secret service"
            )
        return secrets.configured(name)

    @property
    def withdrawn_tool_modules(self) -> frozenset[str]:
        return self._registry.withdrawn_tool_modules

    def _allows(self, surface_name: str) -> bool:
        allowed_surfaces = self._allowed_surfaces
        if allowed_surfaces is None:
            return True
        return PluginSurface(surface_name) in allowed_surfaces

    def _module_is_withdrawn(self, module: str) -> bool:
        """Whether this run declares no surface for one named tool module.

        The sibling of `_allows`, at the module grain rather than the surface
        grain, and answered from the frozen set the composition root resolved
        once onto the shared registry. A withdrawn module reaches no registry, so its tools, its
        Handles and its `man()` entries are absent rather than present and
        refused; nothing here refuses a call, because there is no callable
        left to refuse.
        """

        return bool(module) and module in self._registry.withdrawn_tool_modules

    def _register_tool_surface(self, declaration: PluginToolSurfaceDocument) -> None:
        """Declare one tool surface in declaration form."""
        if not self._allows("tool"):
            return
        if self._module_is_withdrawn(declaration.module):
            return
        module = declaration.module
        for handle in declaration.handles:
            self._registry.register_handle_spec(
                handle, owner=self._registration_owner, declaring_module=module
            )
        for tool in declaration.tools:
            self._registry.register_tool_spec(
                tool, module=module, owner=self._registration_owner
            )
        if not module and declaration.doc_parent_module_name:
            for tool in declaration.tools:
                self._registry.register_top_level_tool_doc_parent(
                    tool.contract.name,
                    declaration.doc_parent_module_name,
                    owner=self._registration_owner,
                )
        for module_docs in declaration.module_docs:
            self._registry.register_module_docs(
                module_docs.module_name,
                module_docs.docs,
                tier=module_docs.tier,
                parent_module_name=module_docs.parent_module_name,
                owner=self._registration_owner,
            )
        for module_shape_docs in declaration.module_shape_docs:
            self._registry.register_module_shape_docs(
                module_shape_docs.module_name,
                module_shape_docs.shapes,
                owner=self._registration_owner,
            )
        for top_level_shape_docs in declaration.top_level_shape_docs:
            self._registry.register_top_level_tool_shape_docs(
                top_level_shape_docs.tool_name,
                top_level_shape_docs.shapes,
                owner=self._registration_owner,
            )
        if declaration.taught_passages:
            require_passages_occur(
                declaration.taught_passages,
                _declared_texts(declaration),
                owner=f"PluginContext.declare_tool_surface[{self.plugin_name}]",
            )
            self._registry.register_taught_passages(
                declaration.taught_passages,
                owner=self._registration_owner,
            )
        if declaration.skill_taught_passages:
            self._registry.register_skill_taught_passages(
                declaration.skill_taught_passages,
                owner=self._registration_owner,
            )
        for handle_factory in declaration.module_handle_factories:
            self._registry.register_module_handle_factory(
                handle_factory.module_name,
                handle_factory.factory,
                owner=self._registration_owner,
            )

    def apply_document(
        self,
        document: PluginDeclarationDocument,
        *,
        package: PluginModulePackage,
        resolve_reference: Callable[
            [PluginModulePackage, PluginCallableReference], object
        ],
        load_module: Callable[[PluginModulePackage, str], ModuleType],
    ) -> None:
        """Materialize admitted metadata and owner-scoped deferred runtime slots."""
        if document.content_digest != package.content_digest:
            raise ValueError(
                "Plugin declaration document does not match its package digest"
            )
        self._registry.handle_classes.bind_resolver(resolve_reference)
        runtime_context = PluginRuntimeContext(
            plugin_name=self.plugin_name,
            instance_key=self.instance_key,
            implementations=PluginImplementations(
                module_loader=load_module
            ).for_package(package),
            gateway_specs=self._registry,
            withdrawn_tool_modules=self._registry.withdrawn_tool_modules,
            secret_service=self._secrets,
            egress_factory=self._egress,
            shell_service=self._shell_runtime,
            context_secret_resolver_factory=self._context_secret_resolver_factory,
            llm_registry=self._llm_registry,
            mcp_sign_in=self._mcp_sign_in,
        )

        def runtime[Runtime](
            reference: PluginCallableReference, expected: type[Runtime]
        ) -> DeferredRuntime[Runtime]:
            return DeferredRuntime(
                package, reference, runtime_context, expected, resolve_reference
            )

        for declaration in document.tools:
            if not self._allows("tool") or self._module_is_withdrawn(
                declaration.module
            ):
                continue
            bound = declaration.model_copy(
                update={
                    "tools": tuple(
                        tool.model_copy(
                            update={
                                "package": package,
                                "check_failed": tool.check_failed.model_copy(
                                    update={"package": package}
                                )
                                if tool.check_failed is not None
                                else None,
                            }
                        )
                        for tool in declaration.tools
                    ),
                    "handles": tuple(
                        handle.model_copy(
                            update={
                                "binding": handle.binding.model_copy(
                                    update={"package": package}
                                )
                            }
                        )
                        for handle in declaration.handles
                    ),
                    "module_handle_factories": tuple(
                        factory.model_copy(
                            update={
                                "factory": factory.factory.model_copy(
                                    update={"package": package}
                                )
                            }
                        )
                        for factory in declaration.module_handle_factories
                    ),
                }
            )
            self._register_tool_surface(bound)
            for registrar in declaration.kernel_op_registrars:
                drivers = self._driver_registry
                if drivers is None:
                    raise RuntimeError(
                        "Plugin runtime declarations require the Host driver registry"
                    )
                deferred = deferred_registrar(
                    registrar, runtime(registrar.factory, PluginKernelOpRegistrar)
                )
                drivers.install_execution_registrar(
                    deferred,
                    owner=self._registration_owner,
                    scope=self._contribution_scope,
                    module=declaration.module or None,
                )
                self._registry.register_shutdown_callback(
                    deferred.shutdown, owner=self._registration_owner
                )
        if self._allows("provider"):
            for declaration in document.providers:
                self._registry.register_provider(
                    provider_spec(
                        declaration, runtime(declaration.factory, ProviderSpec)
                    ),
                    owner=self._registration_owner,
                    scope=self._contribution_scope,
                )
        if self._allows("im"):
            for declaration in document.gateways:
                self._registry.register_gateway(
                    gateway_spec(
                        declaration, runtime(declaration.factory, IMProviderSpec)
                    ),
                    owner=self._registration_owner,
                    declared_by=self.plugin_name,
                )
        if self._allows("memory"):
            for declaration in document.memory:
                self._registry.register_memory(
                    DeferredMemory(
                        declaration, runtime(declaration.factory, MemoryRuntime)
                    ),
                    owner=self._registration_owner,
                )
        if self._allows("port"):
            port_runtimes: dict[
                PluginCallableReference, DeferredRuntime[PluginPortHandler]
            ] = {}
            for declaration in document.ports:
                for port in declaration.ports:
                    self._registry.register_port(port, owner=self._registration_owner)
                for provider in declaration.providers:
                    handler_runtime = port_runtimes.get(provider.factory)
                    if handler_runtime is None:
                        handler_runtime = runtime(provider.factory, PluginPortHandler)
                        port_runtimes[provider.factory] = handler_runtime
                    self._registry.register_port_provider(
                        PluginPortProvider(
                            port_name=provider.port_name,
                            provider=DeferredPort(handler_runtime),
                            timeout_ms=provider.timeout_ms,
                        ),
                        owner=self._registration_owner,
                    )
        for declaration in document.ui:
            self._register_ui(
                declaration.model_copy(update={"plugin_root": package.root})
            )
        if self._allows("hook"):
            for declaration in document.hooks:
                for hook in declaration.hooks:
                    self._registry.register_hook(
                        hook.phase,
                        DeferredHook(hook, runtime(hook.factory, Hook)),
                        tool_names=hook.tool_names,
                        owner=self._registration_owner,
                    )
        if self._allows("data_plane"):
            for declaration in document.data_plane:
                source = declaration.paths
                if source is None:
                    reference = declaration.provider
                    if reference is None:
                        raise ValueError("Plugin data-plane declaration has no source")
                    source = DataPlaneProviderBinding(
                        provider=DeferredContent(package, reference, resolve_reference)
                    )
                self._registry.register_data_plane_surface(
                    DataPlaneSurfaceBinding(
                        section_kind=declaration.section_kind,
                        title=declaration.title,
                        source=source,
                        placement=declaration.placement,
                    ),
                    owner=self._registration_owner,
                )
        if self._allows("message_guide"):
            for declaration in document.message_guides:
                for contribution in declaration.contributions:
                    self._registry.register_message_guide_contribution(
                        MessageGuideContribution(
                            target=contribution.target,
                            contributor_id=contribution.contributor_id,
                            contributor=DeferredGuide(
                                package, contribution.contributor, resolve_reference
                            ),
                            injection_rule=contribution.injection_rule,
                        ),
                        owner=self._registration_owner,
                        instance_key=self.instance_key,
                    )
        if self._allows("config"):
            for declaration in document.config:
                for provider in declaration.config_providers:
                    self._registry.register_plugin_config_provider(
                        DeferredConfigProvider(
                            provider,
                            runtime(provider.factory, RegisteredPluginConfigProvider),
                            runtime_context.gateway_specs,
                        ),
                        owner=self._registration_owner,
                        plugin_name=provider.plugin_name or self.plugin_name,
                    )
        for declaration in document.runtime_config:
            provider = declaration.im_config_provider
            if provider is not None:
                self._registry.register_im_config_provider(
                    DeferredConfigProvider(
                        provider,
                        runtime(provider.factory, RegisteredPluginConfigProvider),
                        runtime_context.gateway_specs,
                    ),
                    owner=self._registration_owner,
                )
            # These projection readers are runtime callable references and resolve
            # only when a configuration read requests the projection.
            browser = declaration.browser_runtime_config_reader
            if browser is not None:
                self._registry.register_browser_runtime_config_reader(
                    DeferredBrowserReader(package, browser, resolve_reference),
                    owner=self._registration_owner,
                )
            mcp = declaration.mcp_effective_servers_reader
            if mcp is not None:
                self._registry.register_mcp_effective_servers_reader(
                    DeferredMcpReader(package, mcp, resolve_reference),
                    owner=self._registration_owner,
                )

    def _register_ui(self, declaration: PluginUiSurfaceDeclaration) -> None:
        """Declare one UI view surface."""
        if not self._allows("ui"):
            return
        semantic_plugin_name = (
            self.plugin_name if self.instance_key is None else self.instance_key.name
        )
        self._registry.register_ui(
            declaration.view,
            owner=self._registration_owner,
            plugin_name=semantic_plugin_name,
            instance_key=self.instance_key,
            plugin_root=declaration.plugin_root,
            dashboard_debug_only=declaration.dashboard_debug_only,
        )

    def validate_ui_port_references(self, view: UiView) -> None:
        """Validate a manifest UI against this plugin's declared ports."""
        validate_ui_port_references(
            name=self.plugin_name,
            requires_host_bridge=view.requires_host_bridge,
            requested_ports=view.ports,
            declared_ports=self._registry.list_plugin_ports_for_owner(
                self._registration_owner
            ),
        )

    def for_plugin(
        self,
        plugin_name: str,
        *,
        allowed_surfaces: PluginSurfaceSet | None = None,
        default_driver_registry: PluginDriverRegistry | None = None,
        default_shell_runtime: PluginShellRuntime | None = None,
        default_egress: HostConfiguredEgressFactory | None = None,
    ) -> PluginContext:
        """Share Host registries, filling only absent runtime collaborators.

        Defaults never replace capabilities the Host already supplied.
        """
        child_allowed_surfaces = (
            self._allowed_surfaces if allowed_surfaces is None else allowed_surfaces
        )
        context = PluginContext(
            plugin_name=plugin_name,
            instance_key=self.instance_key,
            registry=self._registry,
            driver_registry=(
                default_driver_registry
                if self._driver_registry is None
                else self._driver_registry
            ),
            secrets=self._secrets,
            egress=default_egress if self._egress is None else self._egress,
            llm_registry=self._llm_registry,
            shell_runtime=(
                default_shell_runtime
                if self._shell_runtime is None
                else self._shell_runtime
            ),
            context_secret_resolver_factory=self._context_secret_resolver_factory,
            mcp_sign_in=self._mcp_sign_in,
            allowed_surfaces=child_allowed_surfaces,
        )
        if context.instance_key is not None:
            context._registry.register_tool_result_source_name(
                owner=context._registration_owner,
                source_name=plugin_name,
            )
        return context

    def registration_snapshot(self) -> PluginRegistrationSnapshot:
        return self._registry.snapshot()

    def provided_surfaces_since(
        self,
        before: PluginRegistrationSnapshot,
    ) -> PluginSurfaceSet:
        return self._registry._provided_surfaces_since(before)

    def validate_all_contract_references(self) -> None:
        """Validate cross-handle references across all registered tools and handles."""
        self._registry.validate_contract_references()

    def rollback_registration(self) -> None:
        driver_registry = self._driver_registry
        if driver_registry is not None:
            driver_registry.release_owner(self._registration_owner)
        self._registry.unregister_owner(self._registration_owner)


__all__ = [
    "PluginContext",
    "PluginDriverRegistry",
]
