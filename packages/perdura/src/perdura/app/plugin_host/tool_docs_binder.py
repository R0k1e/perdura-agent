"""Tool docs binder for owner-scoped Plugin registrations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING

from perdura.abi.execution.interaction_mode import RunInteractionMode
from perdura.abi.notice.message_transform import (
    MAILBOX_META_SHAPE,
)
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
from perdura.abi.tool.control_status import CONTROL_STATUS_SHAPE
from perdura.abi.tool.documentation_snapshot import (
    ModuleNodeSnapshot,
    ToolDocsSnapshot,
    fill_snapshot_bounds,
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
    SkillTaughtPassages,
    TaughtPassage,
    require_passages_occur,
    without_withdrawn_passages,
)
from perdura.kernel.context.resolution import ResolvedContext

if TYPE_CHECKING:
    from perdura.app.plugin_host.registry import PluginRegistry


def _primary_handle_module(spec: HandleSpec, declaring_modules: Collection[str]) -> str:
    """The module whose docs declare this Handle's bound placeholders."""

    modules = {module for module in declaring_modules if module}
    for module in sorted(modules):
        if spec.visible_prefix == module or spec.visible_prefix.startswith(
            f"{module}."
        ):
            return module
    return min(modules) if modules else ""


def _inherited_module_tier(
    module_name: str,
    declared_tiers: Mapping[str, ModuleTier | None],
    module_parents: Mapping[str, str],
) -> ModuleTier:
    """The tier ``module_name`` declares, or its nearest declaring ancestor's."""

    name = module_name
    tier = declared_tiers.get(name)
    while tier is None:
        parent = module_parents.get(name, "")
        if not parent:
            raise ValueError(
                "PluginRegistry.build_tool_docs_snapshot: no module on the "
                f"parent chain of {module_name!r} declares a tier"
            )
        name = parent
        tier = declared_tiers.get(name)
    return tier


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


def register_module_docs(
    self: PluginRegistry,
    module_name: str,
    docs: ModuleDocs,
    *,
    tier: ModuleTier | None,
    parent_module_name: str = "",
    owner: str = "",
) -> None:
    """Register one module's docs, its parent, and the tier it declares.

    A child module that declares no tier takes its parent's when the docs
    snapshot is built; a root module must declare one.
    """
    normalized_module = module_name.strip()
    if not normalized_module:
        raise ValueError(
            "PluginRegistry.register_module_docs: module_name must be non-empty"
        )
    normalized_parent = parent_module_name.strip()
    if normalized_parent == normalized_module:
        raise ValueError(
            "PluginRegistry.register_module_docs: module cannot be its own parent "
            f"module={normalized_module!r}"
        )
    expected_parent = (
        normalized_module.rsplit(".", 1)[0] if "." in normalized_module else ""
    )
    if expected_parent and not normalized_parent:
        raise ValueError(
            "PluginRegistry.register_module_docs: dotted child modules require "
            "an explicit direct parent "
            f"module={normalized_module!r} expected_parent={expected_parent!r}"
        )
    if normalized_parent and normalized_parent != expected_parent:
        raise ValueError(
            "PluginRegistry.register_module_docs: parent must be the direct "
            "dotted parent "
            f"module={normalized_module!r} parent={normalized_parent!r} "
            f"expected_parent={expected_parent!r}"
        )
    if tier is None and not normalized_parent:
        raise ValueError(
            "PluginRegistry.register_module_docs: a root module declares its "
            f"tier module={normalized_module!r} "
            f"expected one of {[member.value for member in ModuleTier]!r}"
        )
    owner_docs = self._module_docs_by_owner[owner]
    owner_parents = self._module_parents_by_owner[owner]
    owner_tiers = self._module_tiers_by_owner[owner]
    existing = owner_docs.get(normalized_module)
    if existing is not None:
        if existing == docs:
            if (
                owner_parents.get(normalized_module, "") != normalized_parent
                or owner_tiers.get(normalized_module) != tier
            ):
                raise ValueError(
                    "PluginRegistry.register_module_docs: duplicate parent "
                    f"registration owner={owner!r} module={normalized_module!r}"
                )
            return
        raise ValueError(
            "PluginRegistry.register_module_docs: duplicate docs registration "
            f"owner={owner!r} module={normalized_module!r}"
        )
    for registered_owner, registered_docs in self._module_docs_by_owner.items():
        if registered_owner == owner:
            continue
        existing_from_other_owner = registered_docs.get(normalized_module)
        if existing_from_other_owner is None:
            continue
        if existing_from_other_owner == docs:
            other_parent = self._module_parents_by_owner[registered_owner].get(
                normalized_module,
                "",
            )
            other_tier = self._module_tiers_by_owner[registered_owner].get(
                normalized_module
            )
            if other_parent != normalized_parent or other_tier != tier:
                raise ValueError(
                    "PluginRegistry.register_module_docs: duplicate parent "
                    f"module={normalized_module!r}"
                )
            return
        raise ValueError(
            "PluginRegistry.register_module_docs: duplicate module docs "
            f"module={normalized_module!r}"
        )
    owner_docs[normalized_module] = docs
    owner_parents[normalized_module] = normalized_parent
    owner_tiers[normalized_module] = tier


def register_taught_passages(
    self: PluginRegistry,
    passages: tuple[TaughtPassage, ...],
    *,
    owner: str,
) -> None:
    self._taught_passages_by_owner[owner] = (
        *self._taught_passages_by_owner.get(owner, ()),
        *passages,
    )


def register_skill_taught_passages(
    self: PluginRegistry,
    entries: tuple[SkillTaughtPassages, ...],
    *,
    owner: str,
) -> None:
    owner_skills = self._skill_taught_passages_by_owner[owner]
    for entry in entries:
        owner_skills[entry.skill] = (
            *owner_skills.get(entry.skill, ()),
            *entry.passages,
        )


def taught_skill_body(
    self: PluginRegistry,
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

    passages = self._skill_taught_passages_by_owner.get(owner, {}).get(skill, ())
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


def register_top_level_tool_doc_parent(
    self: PluginRegistry,
    tool_name: str,
    parent_module_name: str,
    *,
    owner: str = "",
) -> None:
    """Attach a bare top-level tool to a module node for doc-tree purposes.

    This does not change ``ToolSpec.module`` (the tool keeps binding as a
    bare sandbox name); it only makes the tool discoverable as a member of
    ``parent_module_name`` in the module tree (``man(module)``, the
    ``[modules]`` listing). The module named by ``parent_module_name`` must
    already own registered ``ModuleDocs``.
    """
    normalized_tool = tool_name.strip()
    normalized_parent = parent_module_name.strip()
    if not normalized_tool or not normalized_parent:
        return
    self._top_level_tool_doc_parents_by_owner[owner][normalized_tool] = (
        normalized_parent
    )


def register_module_shape_docs(
    self: PluginRegistry,
    module_name: str,
    shapes: tuple[ShapeDoc, ...],
    *,
    owner: str = "",
) -> None:
    normalized_module = module_name.strip()
    if not normalized_module:
        raise ValueError(
            "PluginRegistry.register_module_shape_docs: module_name must be non-empty"
        )
    if not shapes:
        return
    owner_shapes = self._module_shape_docs_by_owner[owner]
    existing = owner_shapes.get(normalized_module)
    if existing is not None:
        if existing == shapes:
            return
        raise ValueError(
            "PluginRegistry.register_module_shape_docs: duplicate shape docs "
            f"owner={owner!r} module={normalized_module!r}"
        )
    owner_shapes[normalized_module] = shapes


def register_top_level_tool_shape_docs(
    self: PluginRegistry,
    tool_name: str,
    shapes: tuple[ShapeDoc, ...],
    *,
    owner: str = "",
) -> None:
    normalized_tool_name = tool_name.strip()
    if not normalized_tool_name:
        raise ValueError(
            "PluginRegistry.register_top_level_tool_shape_docs: tool_name must be non-empty"
        )
    if not shapes:
        return
    owner_shapes = self._top_level_tool_shape_docs_by_owner[owner]
    existing = owner_shapes.get(normalized_tool_name)
    if existing is not None:
        if existing == shapes:
            return
        raise ValueError(
            "PluginRegistry.register_top_level_tool_shape_docs: duplicate shape docs "
            f"owner={owner!r} tool_name={normalized_tool_name!r}"
        )
    owner_shapes[normalized_tool_name] = shapes


def get_module_docs(self: PluginRegistry, module_name: str) -> ModuleDocs | None:
    for owner_docs in self._module_docs_by_owner.values():
        docs = owner_docs.get(module_name)
        if docs is not None:
            return docs
    return None


def build_context_tool_docs_snapshot(
    self: PluginRegistry,
    configuration: ResolvedContext,
) -> ToolDocsSnapshot:
    """Project registered callables using actual role and interaction facts."""
    withdrawn = (
        frozenset({PERSON_PRESENT_TOOL_MODULE})
        if configuration.settings.interaction_mode is RunInteractionMode.NON_INTERACTIVE
        else frozenset()
    )
    # Presentation only: hide the creation entrance and its teaching. Do not
    # withdraw the agents module, or AgentHandle would leave with it.
    if configuration.settings.subagents_enabled is False:
        withdrawn = withdrawn | frozenset({AGENT_CREATE_SURFACE})
    role = configuration.layer
    disabled = {item.name for item in configuration.plugins if item.binding is None}
    excluded = frozenset(
        owner
        for owner, name in self._tool_result_source_names_by_owner.items()
        if name in disabled
    )
    snapshot = self.build_tool_docs_snapshot(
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
        for passages in self._taught_passages_by_owner.values()
        for passage in passages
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
    self: PluginRegistry,
    *,
    excluded_plugins: frozenset[str] = frozenset(),
    tool_specs: tuple[ToolSpec, ...] | None = None,
    extra_withdrawn_modules: frozenset[str] = frozenset(),
) -> ToolDocsSnapshot:
    # Owner-filtered docs view. Module docs are owner-keyed (each module is
    # documented by exactly one owner), so excluding an owner drops its
    # modules. Tools/handles reuse the same owner authority.
    module_docs: dict[str, ModuleDocs] = {}
    module_parents: dict[str, str] = {}
    declared_tiers: dict[str, ModuleTier | None] = {}
    module_shapes: dict[str, tuple[str, ...]] = {}
    module_nodes: dict[str, ModuleNodeSnapshot] = {}
    top_level_tool_shapes: dict[str, tuple[str, ...]] = {}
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
    for owner, owner_docs in self._module_docs_by_owner.items():
        if owner in excluded_plugins:
            continue
        for module_name, docs in owner_docs.items():
            module_docs[module_name] = docs
            module_parents[module_name] = self._module_parents_by_owner[owner].get(
                module_name,
                "",
            )
            declared_tiers[module_name] = self._module_tiers_by_owner[owner].get(
                module_name
            )
    for module_name, parent_name in module_parents.items():
        if not parent_name:
            continue
        if parent_name not in module_docs:
            raise ValueError(
                "PluginRegistry.build_tool_docs_snapshot: registered module "
                "parent is missing from docs snapshot "
                f"module={module_name!r} parent={parent_name!r}"
            )
    for owner, owner_module_shapes in self._module_shape_docs_by_owner.items():
        if owner in excluded_plugins:
            continue
        for module_name, shapes in owner_module_shapes.items():
            module_shapes[module_name] = tuple(shape.name for shape in shapes)
            for shape in shapes:
                shape_docs[shape.name] = shape
    for (
        owner,
        owner_tool_shapes,
    ) in self._top_level_tool_shape_docs_by_owner.items():
        if owner in excluded_plugins:
            continue
        for tool_name, shapes in owner_tool_shapes.items():
            top_level_tool_shapes[tool_name] = tuple(shape.name for shape in shapes)
            for shape in shapes:
                shape_docs[shape.name] = shape
    effective_tool_specs = (
        self.visible_tool_specs(excluded_plugins=excluded_plugins)
        if tool_specs is None
        else tool_specs
    )
    withdrawn = self.withdrawn_tool_modules | extra_withdrawn_modules
    effective_handle_specs = self._iter_handle_specs(excluded_plugins=excluded_plugins)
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
    member_top_level_tool_names_by_module: dict[str, list[str]] = defaultdict(list)
    top_level_tool_names = {
        spec.name for spec in effective_tool_specs if not spec.module
    }
    for owner, doc_parents in self._top_level_tool_doc_parents_by_owner.items():
        if owner in excluded_plugins:
            continue
        for tool_name, parent_module_name in doc_parents.items():
            if tool_name not in top_level_tool_names:
                continue
            if parent_module_name not in module_docs:
                continue
            member_top_level_tool_names_by_module[parent_module_name].append(tool_name)
    for module_name in module_docs:
        parent_full_name = module_parents.get(module_name, "")
        module_nodes[module_name] = ModuleNodeSnapshot(
            full_name=module_name,
            tier=_inherited_module_tier(module_name, declared_tiers, module_parents),
            parent_full_name=parent_full_name,
            member_top_level_tool_names=tuple(
                sorted(set(member_top_level_tool_names_by_module.get(module_name, [])))
            ),
            shape_names=module_shapes.get(module_name, ()),
        )
    taught = _TaughtText(
        passages=tuple(
            passage
            for passages in self._taught_passages_by_owner.values()
            for passage in passages
            if passage.module in withdrawn
        ),
        withdrawn_modules=withdrawn,
    )
    taught_module_docs = {
        name: taught.module_docs(docs) for name, docs in module_docs.items()
    }
    taught_shape_docs = {
        name: taught.shape(shape) for name, shape in shape_docs.items()
    }
    taught_tool_specs = tuple(taught.tool(spec) for spec in effective_tool_specs)
    taught_handle_specs = tuple(taught.handle(spec) for spec in effective_handle_specs)
    handle_by_type = {spec.handle_type: spec for spec in taught_handle_specs}
    (
        filled_module_docs,
        filled_shape_docs,
        filled_tool_specs,
        filled_handle_specs,
    ) = fill_snapshot_bounds(
        module_docs=taught_module_docs,
        shape_docs=taught_shape_docs,
        module_shapes=module_shapes,
        top_level_tool_shapes=top_level_tool_shapes,
        tool_specs=taught_tool_specs,
        handle_specs=taught_handle_specs,
        handle_modules={
            handle_type: _primary_handle_module(handle_by_type[handle_type], declaring)
            for handle_type, declaring in self._handle_declaring_modules.items()
            if handle_type in handle_by_type
        },
    )
    return ToolDocsSnapshot(
        module_nodes=module_nodes,
        module_docs=filled_module_docs,
        top_level_tool_shapes=top_level_tool_shapes,
        shape_docs=filled_shape_docs,
        tool_specs=filled_tool_specs,
        handle_specs=filled_handle_specs,
        withdrawn_modules=tuple(sorted(withdrawn)),
        absent_modules=dict(self.absent_tool_modules),
    )
