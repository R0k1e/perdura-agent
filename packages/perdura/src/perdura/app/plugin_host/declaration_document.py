"""Admission-only declaration collection without runtime capabilities."""

from __future__ import annotations

from collections.abc import Collection, Iterator
from types import ModuleType

from perdura.abi.notice.message_declaration import (
    StoredMessageDefinition,
    StoredMessagePresentation,
)
from perdura.abi.plugin.declaration_document import (
    PluginConfigSurfaceDocument,
    PluginDataPlaneSurfaceDocument,
    PluginDeclarationDocument,
    PluginGatewaySurfaceDocument,
    PluginHandleClassSpec,
    PluginHookSurfaceDocument,
    PluginMemorySurfaceDocument,
    PluginMessageGuideSurfaceDocument,
    PluginPortSurfaceDocument,
    PluginProviderSurfaceDocument,
    PluginRuntimeConfigSurfaceDocument,
    PluginToolSurfaceDocument,
)
from perdura.abi.plugin.declarations import (
    PluginModuleHandleFactoryDeclaration,
    PluginToolSurfaceDeclaration,
    PluginUiSurfaceDeclaration,
)
from perdura.abi.plugin.module_reference import (
    PluginModulePackage,
    package_module_reference,
)
from perdura.abi.plugin.sandbox_bindings import (
    CallableBindingSpec,
    ClassBindingSpec,
    ToolClassSpec,
)
from perdura.abi.tool.documentation_snapshot import fill_snapshot_bounds
from perdura.abi.tool.specification import HandleSpec
from perdura.abi.tool.taught_passage import require_passages_occur
from perdura.app.plugin_host.tool_admission import (
    handle_class_spec,
    validated_tool_class_spec,
)
from perdura.primitive.identities import PluginContentDigest


def _primary_handle_module(spec: HandleSpec, declaring_modules: Collection[str]) -> str:
    """The module whose docs declare this Handle's bound placeholders."""

    modules = {module for module in declaring_modules if module}
    for module in sorted(modules):
        if spec.visible_prefix == module or spec.visible_prefix.startswith(
            f"{module}."
        ):
            return module
    return min(modules) if modules else ""


def _declared_texts(surface: PluginToolSurfaceDocument) -> Iterator[str]:
    """Every Agent-facing text one tool surface carries."""

    for page in surface.module_docs:
        yield page.docs.prompt_summary
        yield page.docs.info_doc
    for group in (*surface.module_shape_docs, *surface.top_level_shape_docs):
        for shape in group.shapes:
            yield shape.summary
            yield from (field.description for field in shape.fields)
    for tool in surface.tools:
        yield tool.contract.description
        yield tool.contract.signature
    for handle in surface.handles:
        yield handle.contract.description
        for method in handle.contract.methods:
            yield method.description
            yield method.signature
        yield from (
            description for _, description in handle.contract.state.field_descriptions
        )


class PluginDeclarationCollector:
    """The object a package's register function receives in the admission child."""

    def __init__(
        self,
        *,
        content_digest: PluginContentDigest,
        plugin_name: str = "",
        package: PluginModulePackage | None = None,
        registration_module: ModuleType | None = None,
    ) -> None:
        self._content_digest = content_digest
        self._plugin_name = plugin_name
        self._package = package
        self._registration_module = registration_module
        self._tools: list[PluginToolSurfaceDocument] = []
        self._gateways: list[PluginGatewaySurfaceDocument] = []
        self._providers: list[PluginProviderSurfaceDocument] = []
        self._memory: list[PluginMemorySurfaceDocument] = []
        self._ports: list[PluginPortSurfaceDocument] = []
        self._ui: list[PluginUiSurfaceDeclaration] = []
        self._message_guides: list[PluginMessageGuideSurfaceDocument] = []
        self._hooks: list[PluginHookSurfaceDocument] = []
        self._data_plane: list[PluginDataPlaneSurfaceDocument] = []
        self._config: list[PluginConfigSurfaceDocument] = []
        self._runtime_config: list[PluginRuntimeConfigSurfaceDocument] = []

    def _binding(self, module: str, attribute: str) -> ClassBindingSpec:
        package = self._package
        if package is None:
            return ClassBindingSpec(module=module, cls=attribute)
        reference = package_module_reference(package, module, attribute)
        return ClassBindingSpec(module=reference.module, cls=reference.attribute)

    def _tool(self, spec: ToolClassSpec) -> ToolClassSpec:
        binding = self._binding(spec.module, spec.cls)
        failure = spec.check_failed
        return spec.model_copy(
            update={
                "module": binding.module,
                "cls": binding.cls,
                "check_failed": (
                    self._binding(failure.module, failure.cls)
                    if failure is not None
                    else None
                ),
            }
        )

    def _module_handle_factory(
        self, declaration: PluginModuleHandleFactoryDeclaration
    ) -> PluginModuleHandleFactoryDeclaration:
        package = self._package
        if package is None:
            return declaration
        factory = declaration.factory
        reference = package_module_reference(package, factory.module, factory.callable)
        return PluginModuleHandleFactoryDeclaration(
            module_name=declaration.module_name,
            factory=CallableBindingSpec(
                module=reference.module, callable=reference.attribute
            ),
        )

    def declare_tool_surface(
        self, declaration: PluginToolSurfaceDocument | PluginToolSurfaceDeclaration
    ) -> None:
        if isinstance(declaration, PluginToolSurfaceDocument):
            self._tools.append(declaration)
            return
        handles: list[PluginHandleClassSpec] = []
        for handle in declaration.handles:
            captured = handle_class_spec(handle)
            binding = captured.binding
            if captured.abi_identity is not None:
                module = self._registration_module
                aliases = (
                    ()
                    if module is None
                    else tuple(
                        name
                        for name, value in vars(module).items()
                        if name.isidentifier() and value is handle
                    )
                )
                if module is None or not aliases:
                    raise ValueError(
                        f"Shared ABI Handle {captured.abi_identity!r} requires a named registration-module alias"
                    )
                binding = ClassBindingSpec(
                    module=module.__name__, cls=sorted(aliases)[0]
                )
            handles.append(
                PluginHandleClassSpec(
                    binding=self._binding(binding.module, binding.cls),
                    contract=captured.contract,
                    abi_identity=captured.abi_identity,
                )
            )
        self._tools.append(
            PluginToolSurfaceDocument(
                module=declaration.module,
                doc_parent_module_name=declaration.doc_parent_module_name,
                tools=tuple(
                    self._tool(
                        validated_tool_class_spec(tool, module=declaration.module)
                    )
                    for tool in declaration.tools
                ),
                handles=tuple(handles),
                module_docs=declaration.module_docs,
                module_shape_docs=declaration.module_shape_docs,
                top_level_shape_docs=declaration.top_level_shape_docs,
                module_handle_factories=tuple(
                    self._module_handle_factory(factory)
                    for factory in declaration.module_handle_factories
                ),
                kernel_op_registrars=declaration.kernel_op_registrars,
                taught_passages=declaration.taught_passages,
                skill_taught_passages=declaration.skill_taught_passages,
            )
        )

    def declare_gateway_surface(
        self, declaration: PluginGatewaySurfaceDocument
    ) -> None:
        self._gateways.append(declaration)

    def declare_provider_surface(
        self, declaration: PluginProviderSurfaceDocument
    ) -> None:
        self._providers.append(declaration)

    def declare_memory_surface(self, declaration: PluginMemorySurfaceDocument) -> None:
        self._memory.append(declaration)

    def declare_port_surface(self, declaration: PluginPortSurfaceDocument) -> None:
        self._ports.append(declaration)

    def declare_ui_surface(self, declaration: PluginUiSurfaceDeclaration) -> None:
        self._ui.append(declaration)

    def declare_message_guide_surface(
        self,
        declaration: PluginMessageGuideSurfaceDocument,
    ) -> None:
        package = self._package
        if package is None:
            self._message_guides.append(declaration)
            return
        self._message_guides.append(
            declaration.model_copy(
                update={
                    "contributions": tuple(
                        contribution.model_copy(
                            update={
                                "contributor": package_module_reference(
                                    package,
                                    contribution.contributor.module,
                                    contribution.contributor.attribute,
                                )
                            }
                        )
                        for contribution in declaration.contributions
                    )
                }
            )
        )

    def declare_hook_surface(self, declaration: PluginHookSurfaceDocument) -> None:
        self._hooks.append(declaration)

    def declare_data_plane_surface(
        self, declaration: PluginDataPlaneSurfaceDocument
    ) -> None:
        self._data_plane.append(declaration)

    def declare_plugin_config_surface(
        self, declaration: PluginConfigSurfaceDocument
    ) -> None:
        self._config.append(declaration)

    def declare_runtime_config_surface(
        self, declaration: PluginRuntimeConfigSurfaceDocument
    ) -> None:
        self._runtime_config.append(declaration)

    def _filled_tool_surfaces(self) -> tuple[PluginToolSurfaceDocument, ...]:
        docs = {
            item.module_name: item.docs
            for surface in self._tools
            for item in surface.module_docs
        }
        shapes = {
            shape.name: shape
            for surface in self._tools
            for group in (*surface.module_shape_docs, *surface.top_level_shape_docs)
            for shape in group.shapes
        }
        tools = tuple(
            tool.contract.model_copy(update={"module": surface.module})
            for surface in self._tools
            for tool in surface.tools
        )
        handles = {
            handle.contract.handle_type: handle.contract
            for surface in self._tools
            for handle in surface.handles
        }
        declaring_modules: dict[str, set[str]] = {}
        for surface in self._tools:
            for handle in surface.handles:
                declaring_modules.setdefault(handle.contract.handle_type, set()).add(
                    surface.module
                )
        filled_docs, filled_shapes, filled_tools, filled_handles = fill_snapshot_bounds(
            module_docs=docs,
            shape_docs=shapes,
            module_shapes={
                item.module_name: tuple(shape.name for shape in item.shapes)
                for surface in self._tools
                for item in surface.module_shape_docs
            },
            top_level_tool_shapes={
                item.tool_name: tuple(shape.name for shape in item.shapes)
                for surface in self._tools
                for item in surface.top_level_shape_docs
            },
            tool_specs=tools,
            handle_specs=tuple(handles.values()),
            handle_modules={
                name: _primary_handle_module(contract, declaring_modules[name])
                for name, contract in handles.items()
            },
        )
        tools_by_name = {tool.qualified_name: tool for tool in filled_tools}
        handles_by_name = {handle.handle_type: handle for handle in filled_handles}
        return tuple(
            surface.model_copy(
                update={
                    "tools": tuple(
                        tool.model_copy(
                            update={
                                "contract": tools_by_name[
                                    f"{surface.module}.{tool.contract.name}"
                                    if surface.module
                                    else tool.contract.name
                                ]
                            }
                        )
                        for tool in surface.tools
                    ),
                    "handles": tuple(
                        handle.model_copy(
                            update={
                                "contract": handles_by_name[handle.contract.handle_type]
                            }
                        )
                        for handle in surface.handles
                    ),
                    "module_docs": tuple(
                        item.model_copy(update={"docs": filled_docs[item.module_name]})
                        for item in surface.module_docs
                    ),
                    "module_shape_docs": tuple(
                        item.model_copy(
                            update={
                                "shapes": tuple(
                                    filled_shapes[shape.name] for shape in item.shapes
                                )
                            }
                        )
                        for item in surface.module_shape_docs
                    ),
                    "top_level_shape_docs": tuple(
                        item.model_copy(
                            update={
                                "shapes": tuple(
                                    filled_shapes[shape.name] for shape in item.shapes
                                )
                            }
                        )
                        for item in surface.top_level_shape_docs
                    ),
                }
            )
            for surface in self._tools
        )

    def document(
        self,
        *,
        message_definitions: tuple[StoredMessageDefinition, ...] = (),
        message_presentations: tuple[StoredMessagePresentation, ...] = (),
    ) -> PluginDeclarationDocument:
        tools = self._filled_tool_surfaces()
        for surface in tools:
            require_passages_occur(
                surface.taught_passages,
                _declared_texts(surface),
                owner=f"declare_tool_surface[{self._plugin_name}]",
            )
        return PluginDeclarationDocument(
            content_digest=self._content_digest,
            tools=tools,
            gateways=tuple(self._gateways),
            providers=tuple(self._providers),
            memory=tuple(self._memory),
            ports=tuple(self._ports),
            ui=tuple(self._ui),
            message_guides=tuple(self._message_guides),
            hooks=tuple(self._hooks),
            data_plane=tuple(self._data_plane),
            config=tuple(self._config),
            runtime_config=tuple(self._runtime_config),
            message_definitions=message_definitions,
            message_presentations=message_presentations,
        )
