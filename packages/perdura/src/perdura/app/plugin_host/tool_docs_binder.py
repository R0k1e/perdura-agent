"""The Agent-facing documentation read from the registered tool surfaces."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.notice.message_transform import (
    MAILBOX_META_SHAPE,
)
from perdura.abi.plugin.declarations import PluginModuleDocsDeclaration
from perdura.abi.plugin.interaction_protocol import (
    PERSON_PRESENT_HANDLE_TYPES,
    PERSON_PRESENT_METHODS,
    PERSON_PRESENT_TOOL_MODULE,
)
from perdura.abi.plugin.permission import (
    PERMISSIONS_METHODS,
    PERMISSIONS_TOOL_MODULE,
    module_is_withdrawn,
)
from perdura.abi.tool.agent_handle import (
    AGENT_CREATE_SURFACE,
    CONTEXT_SEARCH_HANDLE_TYPE,
    CONTEXT_SEARCH_METHOD,
    CONTEXT_SEARCH_TOOL_MODULE,
)
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.control_status import CONTROL_STATUS_SHAPE
from perdura.abi.tool.documentation_snapshot import (
    ModuleNodeSnapshot,
    ToolDocsSnapshot,
)
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import ShapeDoc
from perdura.abi.tool.specification import (
    HANDLE_STATE_RESULT_SHAPE,
    AsyncResultProtocol,
    CancellableProtocol,
    HandleMethodSpec,
    HandleProtocolSpec,
    HandleSpec,
    HistoricalProtocol,
    ModuleTier,
    ObservableProtocol,
    SessionProtocol,
    ToolSpec,
)
from perdura.abi.tool.taught_passage import (
    TaughtPassage,
    require_passages_occur,
    without_withdrawn_passages,
)
from perdura.kernel.context.resolution import ResolvedContext

if TYPE_CHECKING:
    from perdura.app.plugin_host.tool_surfaces import ToolSurfaceRegistry


def _inherited_module_tier(
    module_name: str, pages: Mapping[str, PluginModuleDocsDeclaration]
) -> ModuleTier:
    """The tier ``module_name`` declares, or its nearest declaring ancestor's."""

    page = pages[module_name]
    while page.tier is None:
        page = pages[page.parent_module_name]
    return page.tier


@dataclass(frozen=True)
class _TaughtText:
    """Docs as a run that withdrew some tool modules shows them.

    Each method returns its argument itself when no passage is withdrawn, so
    the complete runtime's docs are the registered objects unchanged.
    """

    passages: tuple[TaughtPassage, ...]
    withdrawn_modules: frozenset[str]

    def _text(self, text: str) -> str:
        return without_withdrawn_passages(
            text, self.passages, withdrawn_modules=self.withdrawn_modules
        )

    def module_docs(self, docs: ModuleDocs) -> ModuleDocs:
        if not self.passages:
            return docs
        return docs.model_copy(
            update={
                "prompt_summary": self._text(docs.prompt_summary),
                "info_doc": self._text(docs.info_doc),
                "items": tuple(
                    item.model_copy(update={"text": self._text(item.text)})
                    for item in docs.items
                ),
            }
        )

    def shape(self, shape: ShapeDoc) -> ShapeDoc:
        if not self.passages:
            return shape
        return shape.model_copy(
            update={
                "summary": self._text(shape.summary),
                "fields": tuple(
                    shape_field.model_copy(
                        update={"description": self._text(shape_field.description)}
                    )
                    for shape_field in shape.fields
                ),
            }
        )

    def tool(self, spec: ToolSpec) -> ToolSpec:
        if not self.passages:
            return spec
        return spec.model_copy(
            update={
                "description": self._text(spec.description),
                "signature": self._text(spec.signature),
            }
        )

    def _method(self, method: HandleMethodSpec) -> HandleMethodSpec:
        return method.model_copy(
            update={
                "description": self._text(method.description),
                "signature": self._text(method.signature),
            }
        )

    def _protocol(self, protocol: HandleProtocolSpec) -> HandleProtocolSpec:
        """A protocol whose declared method a passage may teach."""

        if (
            isinstance(
                protocol,
                AsyncResultProtocol
                | CancellableProtocol
                | ObservableProtocol
                | HistoricalProtocol
                | SessionProtocol,
            )
            and protocol.method is not None
        ):
            return protocol.model_copy(update={"method": self._method(protocol.method)})
        return protocol

    def handle(self, spec: HandleSpec) -> HandleSpec:
        if not self.passages:
            return spec
        return spec.model_copy(
            update={
                "description": self._text(spec.description),
                "custom_methods": tuple(
                    self._method(method) for method in spec.custom_methods
                ),
                "protocols": tuple(
                    self._protocol(protocol) for protocol in spec.protocols
                ),
                "attributes": tuple(
                    attribute.model_copy(
                        update={"description": self._text(attribute.description)}
                    )
                    for attribute in spec.attributes
                ),
                "state": spec.state.model_copy(
                    update={
                        "field_descriptions": tuple(
                            (key, self._text(description))
                            for key, description in spec.state.field_descriptions
                        )
                    }
                ),
            }
        )


def taught_skill_body(
    self: ToolSurfaceRegistry,
    *,
    owner: str,
    skill: str,
    body: str,
    snapshot: ToolDocsSnapshot | None = None,
) -> str:
    """One Skill body as this run shows it to the Agent.

    Every passage ``owner`` declared for ``skill`` must still occur in the
    body; those whose module this run withdrew are dropped.
    """

    passages = tuple(
        passage
        for declaring, surface in self.tool_surfaces()
        if declaring == owner
        for entry in surface.skill_taught_passages
        if entry.skill == skill
        for passage in entry.passages
    )
    require_passages_occur(
        passages,
        (body,),
        owner=f"PluginRegistry.taught_skill_body[{owner}/{skill}]",
    )
    return without_withdrawn_passages(
        body,
        passages,
        withdrawn_modules=self.withdrawn_tool_modules
        | (
            frozenset(snapshot.withdrawn_modules)
            if snapshot is not None
            else frozenset()
        ),
        role=snapshot.caller_role if snapshot is not None else None,
    )


@dataclass(frozen=True)
class ContextToolSelection:
    """All that a Context's configuration decides about its tool documentation."""

    role: AgentRole
    withdrawn: frozenset[str]
    excluded: frozenset[str]


def context_tool_selection(
    self: ToolSurfaceRegistry, configuration: ResolvedContext
) -> ContextToolSelection:
    withdrawn = (
        frozenset({PERSON_PRESENT_TOOL_MODULE})
        if configuration.settings.interaction_mode is RunInteractionMode.NON_INTERACTIVE
        else frozenset()
    )
    # Presentation only: hide the creation entrance and its teaching. Do not
    # withdraw the agents module, or AgentHandle would leave with it.
    if configuration.settings.subagents_enabled is False:
        withdrawn = withdrawn | frozenset({AGENT_CREATE_SURFACE})
    disabled = {item.name for item in configuration.plugins if item.binding is None}
    excluded = frozenset(
        owner
        for owner, name in self._tool_result_source_names_by_owner.items()
        if name in disabled
    )
    return ContextToolSelection(configuration.layer, withdrawn, excluded)


def context_tool_docs(
    self: ToolSurfaceRegistry, configuration: ResolvedContext
) -> ToolDocsSnapshot:
    """The registered callables as this Context's role and interaction see them."""

    selection = context_tool_selection(self, configuration)
    return self.tool_docs(selection, lambda: _build_context_tool_docs(self, selection))


def _build_context_tool_docs(
    self: ToolSurfaceRegistry, selection: ContextToolSelection
) -> ToolDocsSnapshot:
    role, withdrawn, excluded = (
        selection.role,
        selection.withdrawn,
        selection.excluded,
    )
    snapshot = build_tool_docs_snapshot(
        self,
        excluded_plugins=excluded,
        tool_specs=tuple(
            spec
            for spec in self.iter_tool_specs()
            if spec.owner not in excluded
            and not module_is_withdrawn(spec.module, withdrawn=withdrawn)
            and spec.availability.allows(role)
            and not (
                AGENT_CREATE_SURFACE in withdrawn
                and spec.qualified_name == AGENT_CREATE_SURFACE
            )
        ),
        extra_withdrawn_modules=withdrawn,
    )

    unavailable_modules = (
        frozenset(
            spec.module
            for spec in self.iter_tool_specs()
            if spec.module and not spec.availability.allows(role)
        )
        - frozenset(spec.module for spec in snapshot.tool_specs)
        - frozenset(
            spec.visible_prefix
            for spec in snapshot.handle_specs
            if spec.availability.allows(role)
        )
    )
    unavailable_modules = frozenset(
        name
        for name in unavailable_modules
        if not any(spec.module.startswith(name + ".") for spec in snapshot.tool_specs)
    )
    role_passages = tuple(
        passage
        for _, surface in self.tool_surfaces()
        for passage in surface.taught_passages
        if not passage.availability.allows(role)
        or module_is_withdrawn(passage.module, withdrawn=unavailable_modules)
    )
    role_text = _TaughtText(
        passages=role_passages,
        withdrawn_modules=frozenset(passage.module for passage in role_passages),
    )
    return snapshot.model_copy(
        update={
            "caller_role": role,
            "withdrawn_modules": tuple(
                sorted(set(snapshot.withdrawn_modules) | unavailable_modules)
            ),
            "tool_specs": tuple(role_text.tool(spec) for spec in snapshot.tool_specs),
            "shape_docs": {
                name: role_text.shape(shape)
                for name, shape in snapshot.shape_docs.items()
            },
            "module_nodes": {
                name: node
                for name, node in snapshot.module_nodes.items()
                if name not in unavailable_modules
            },
            "module_docs": {
                name: role_text.module_docs(docs)
                for name, docs in snapshot.module_docs.items()
                if name not in unavailable_modules
            },
            "handle_specs": tuple(
                role_text.handle(spec).model_copy(
                    update={
                        "omitted_methods": tuple(
                            sorted(
                                set(spec.omitted_methods)
                                | {
                                    method.name
                                    for method in spec.methods
                                    if not method.availability.allows(role)
                                }
                            )
                        )
                    }
                )
                for spec in snapshot.handle_specs
                if spec.availability.allows(role)
            ),
        }
    )


def build_tool_docs_snapshot(
    self: ToolSurfaceRegistry,
    *,
    excluded_plugins: frozenset[str] = frozenset(),
    tool_specs: tuple[ToolSpec, ...] | None = None,
    extra_withdrawn_modules: frozenset[str] = frozenset(),
) -> ToolDocsSnapshot:
    # Each module is documented by one owner, so excluding an owner drops its
    # modules, and its Tools and Handles with them.
    surfaces = tuple(
        surface for _, surface in self.tool_surfaces(excluded_plugins=excluded_plugins)
    )
    # HANDLE_STATE_RESULT_SHAPE documents the universal `state()` contract
    # every HandleSpec.methods carries (`handle_state_contract()`), which
    # is appended to every Handle regardless of which plugin declared it.
    # It is seeded here, at the level that owns the effective snapshot,
    # rather than through any one plugin's `module_shape_docs` /
    # `top_level_shape_docs`, because no single module owns it.
    # CONTROL_STATUS_SHAPE is the same kind of universal: every close,
    # cancel, disconnect and unsubscribe answers with it, across plugins.
    # So is MAILBOX_META_SHAPE, the one list of a mailbox item's `meta` keys,
    # which belongs to the message projection and no module.
    shape_docs: dict[str, ShapeDoc] = {
        HANDLE_STATE_RESULT_SHAPE.name: HANDLE_STATE_RESULT_SHAPE,
        CONTROL_STATUS_SHAPE.name: CONTROL_STATUS_SHAPE,
        MAILBOX_META_SHAPE.name: MAILBOX_META_SHAPE,
    }
    pages = {
        page.module_name: page for surface in surfaces for page in surface.module_docs
    }
    for page in pages.values():
        parent = page.parent_module_name
        if parent and parent not in pages:
            raise ValueError(
                "PluginRegistry.build_tool_docs_snapshot: registered module "
                "parent is missing from docs snapshot "
                f"module={page.module_name!r} parent={parent!r}"
            )
    module_shapes = {
        item.module_name: item.shapes
        for surface in surfaces
        for item in surface.module_shape_docs
        if item.shapes
    }
    top_level_tool_shapes = {
        item.tool_name: item.shapes
        for surface in surfaces
        for item in surface.top_level_shape_docs
        if item.shapes
    }
    # Several plugins may document shapes of one module, so every surface is read.
    for surface in surfaces:
        for group in (*surface.module_shape_docs, *surface.top_level_shape_docs):
            shape_docs.update((shape.name, shape) for shape in group.shapes)
    effective_tool_specs = (
        self.visible_tool_specs(excluded_plugins=excluded_plugins)
        if tool_specs is None
        else tool_specs
    )
    withdrawn = self.withdrawn_tool_modules | extra_withdrawn_modules
    effective_handle_specs = self.list_handle_specs(excluded_plugins=excluded_plugins)
    selected_types = {
        spec.handle_type
        for spec in effective_handle_specs
        if not module_is_withdrawn(spec.visible_prefix, withdrawn=withdrawn)
    }
    effective_handle_specs = tuple(
        spec.model_copy(
            update={
                "attributes": tuple(
                    attribute
                    for attribute in spec.attributes
                    if attribute.return_handle_type in selected_types
                )
            }
        )
        for spec in effective_handle_specs
        if spec.handle_type in selected_types
    )
    if PERSON_PRESENT_TOOL_MODULE in withdrawn:
        omitted = tuple(sorted(PERSON_PRESENT_METHODS))
        effective_handle_specs = tuple(
            spec.model_copy(
                update={
                    "omitted_methods": omitted,
                    "catalog_signed_methods": tuple(
                        name
                        for name in spec.catalog_signed_methods
                        if name not in omitted
                    ),
                }
            )
            if spec.handle_type in PERSON_PRESENT_HANDLE_TYPES
            else spec
            for spec in effective_handle_specs
        )
    if CONTEXT_SEARCH_TOOL_MODULE in withdrawn:
        effective_handle_specs = tuple(
            spec.model_copy(
                update={
                    "omitted_methods": tuple(
                        sorted({*spec.omitted_methods, CONTEXT_SEARCH_METHOD})
                    )
                }
            )
            if spec.handle_type == CONTEXT_SEARCH_HANDLE_TYPE
            else spec
            for spec in effective_handle_specs
        )
    if PERMISSIONS_TOOL_MODULE in withdrawn:
        # Teaching is withdrawn. The ask stays callable, so a withdrawn
        # module must not omit it from the Handle that carries it.
        effective_handle_specs = tuple(
            spec.model_copy(
                update={
                    "omitted_methods": tuple(
                        name
                        for name in spec.omitted_methods
                        if name not in PERMISSIONS_METHODS
                    )
                }
            )
            for spec in effective_handle_specs
        )
    top_level = {spec.name for spec in effective_tool_specs if not spec.module}
    members: dict[str, set[str]] = defaultdict(set)
    for surface in surfaces:
        if not surface.module and surface.doc_parent_module_name:
            members[surface.doc_parent_module_name].update(
                tool.contract.name
                for tool in surface.tools
                if tool.contract.name in top_level
            )
    taught = _TaughtText(
        passages=tuple(
            passage
            for _, surface in self.tool_surfaces()
            for passage in surface.taught_passages
            if passage.module in withdrawn
        ),
        withdrawn_modules=withdrawn,
    )
    return ToolDocsSnapshot(
        module_nodes={
            name: ModuleNodeSnapshot(
                full_name=name,
                tier=_inherited_module_tier(name, pages),
                parent_full_name=page.parent_module_name,
                member_top_level_tool_names=tuple(sorted(members[name])),
                shape_names=tuple(shape.name for shape in module_shapes.get(name, ())),
            )
            for name, page in pages.items()
        },
        module_docs={
            name: taught.module_docs(page.docs) for name, page in pages.items()
        },
        top_level_tool_shapes={
            name: tuple(shape.name for shape in shapes)
            for name, shapes in top_level_tool_shapes.items()
        },
        shape_docs={name: taught.shape(shape) for name, shape in shape_docs.items()},
        tool_specs=tuple(taught.tool(spec) for spec in effective_tool_specs),
        handle_specs=tuple(taught.handle(spec) for spec in effective_handle_specs),
        withdrawn_modules=tuple(sorted(withdrawn)),
        absent_modules=dict(self.absent_tool_modules),
    )
