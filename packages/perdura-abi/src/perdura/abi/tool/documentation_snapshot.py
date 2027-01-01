"""Serializable docs snapshot consumed by sandbox-side info rendering."""

from __future__ import annotations

import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, NamedTuple

from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.bounds import DeclaredBound, fill_bounds
from perdura.abi.tool.module_documentation import ModuleDocs, display_signature
from perdura.abi.tool.projection_shape import handle_state_shape
from perdura.abi.tool.shape_documentation import ShapeDoc, signature_with_inline_shapes
from perdura.abi.tool.specification import (
    HandleMethodSpec,
    HandleSpec,
    ModuleTier,
    ToolSpec,
    ToolTier,
)
from pydantic import BaseModel, ConfigDict, Field, model_validator

_SHAPE_NAME = re.compile(r"\b[A-Z][A-Za-z0-9_]*\b")


class ModuleNodeSnapshot(BaseModel):
    """One explicit module-tree node in the docs snapshot.

    This is structural registry state only. It exists so prompt and ``man()``
    rendering can walk real parent/child module edges instead of inventing
    hierarchy from dotted names. Runtime guide state does not belong here.

    ``tier`` is the tier the module's registration declares, or, for a child
    that declares none, the tier its parent's registration declares.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    full_name: str
    tier: ModuleTier
    parent_full_name: str = ""
    member_top_level_tool_names: tuple[str, ...] = ()
    shape_names: tuple[str, ...] = ()


class AbsentModuleReason(StrEnum):
    """Why a tool module this Host would otherwise declare is not offered."""

    NOT_INSTALLED = "not_installed"


class AbsentModule(BaseModel):
    """One withdrawn tool module the Agent is told is absent, and why.

    The module reaches no registration, so it has no Tool, Handle or
    signature; this record is the one fact the catalog and ``man()`` state
    about it. ``installation`` is the command a person runs to provide it.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    reason: AbsentModuleReason
    installation: str = Field(min_length=1)


class ToolDocsSnapshot(BaseModel):
    """Readonly docs projection copied into the sandbox bootstrap payload.

    The snapshot carries:

    - static-prompt module summaries
    - ``man()`` fallback prose
    - agent-visible callable catalogs
    - fallback field docs for low-frequency structural detail

    Agent-facing signatures must stay directly callable from one read. This
    snapshot must not force the sandbox-side renderer to invent hidden payload
    structure or rewrite callable syntax.

    Local helper fragments that participate in first-call payload construction
    must already be expanded at contract-registration time. The snapshot is a
    transport for canonical public contracts, not a place to recover
    ``InputField``/``ChoiceOption`` semantics later.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    caller_role: AgentRole | None = None
    module_nodes: dict[str, ModuleNodeSnapshot] = Field(default_factory=dict)
    module_docs: dict[str, ModuleDocs] = Field(default_factory=dict)
    top_level_tool_shapes: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    shape_docs: dict[str, ShapeDoc] = Field(default_factory=dict)
    tool_specs: tuple[ToolSpec, ...] = ()
    handle_specs: tuple[HandleSpec, ...] = ()
    # The tool modules this run withdrew, sorted. The docs above already omit
    # every declared passage that teaches one; renderers read this for the
    # text they own themselves (the static definition, man() concepts).
    withdrawn_modules: tuple[str, ...] = ()
    # The withdrawn modules a person can provide, by module name. Each is
    # stated as an unavailable module with its reason instead of being silent.
    absent_modules: dict[str, AbsentModule] = Field(default_factory=dict)
    # Tools, and modules with all below them, that this process does not have
    # although its Host does, each with what the Agent does instead. ``man()``
    # and the name itself state it; the catalog does not list them.
    absent_names: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _add_handle_state_shapes(cls, data: object) -> object:
        """Every Handle's state Shape, derived from its declared projection.

        Derived here, where the snapshot is built from its Handle specs, so
        every snapshot -- the registry's, the sandbox copy, a test fixture --
        carries the same Shapes and no caller can supply a second one.
        """

        if not isinstance(data, Mapping):
            return data
        raw_shapes = data.get("shape_docs")
        shape_docs: dict[str, ShapeDoc] = {
            str(name): (
                shape if isinstance(shape, ShapeDoc) else ShapeDoc.model_validate(shape)
            )
            for name, shape in (
                raw_shapes.items() if isinstance(raw_shapes, Mapping) else ()
            )
        }
        raw_specs = data.get("handle_specs")
        for raw_spec in raw_specs if isinstance(raw_specs, list | tuple) else ():
            spec = (
                raw_spec
                if isinstance(raw_spec, HandleSpec)
                else HandleSpec.model_validate(raw_spec)
            )
            derived = handle_state_shape(spec)
            if derived is None:
                continue
            existing = shape_docs.get(derived.name)
            if existing is not None and existing != derived:
                raise ValueError(
                    "ToolDocsSnapshot: a Shape declared elsewhere collides with "
                    f"{spec.handle_type}'s state Shape; shape={derived.name!r}"
                )
            shape_docs[derived.name] = derived
        return {**data, "shape_docs": shape_docs}

    @model_validator(mode="after")
    def _state_shapes_are_returned_by_their_own_handle(self) -> ToolDocsSnapshot:
        state_shapes = {
            name: shape.handle_state_of
            for name, shape in self.shape_docs.items()
            if shape.handle_state_of
        }
        returns: list[tuple[str, str, str]] = [
            (tool.qualified_name, "", tool.signature) for tool in self.tool_specs
        ]
        returns.extend(
            (
                f"{handle.handle_type}.{method.name}",
                handle.handle_type,
                method.signature,
            )
            for handle in self.handle_specs
            for method in handle.methods
        )
        for label, owner, signature in returns:
            _head, _arrow, return_text = display_signature(signature).rpartition("->")
            for name in _SHAPE_NAME.findall(return_text):
                state_of = state_shapes.get(name)
                if state_of is not None and state_of != owner:
                    raise ValueError(
                        f"ToolDocsSnapshot: {label} returns {name}, the state "
                        f"Shape of {state_of}; only {state_of}'s own methods may"
                    )
        return self


class CallableContractKind(StrEnum):
    """Which of the two branches a resolved callable contract matched.

    CAP-012: a guide states which kind of contract it names -- a module-owned
    callable as the call to make, a Handle method as a method to call on the
    Handle the guide is about -- read from here rather than authored per
    contributor, so every guide contributor states the same fact the same way.
    """

    MODULE_TOOL = "module_tool"
    HANDLE_METHOD = "handle_method"


class ResolvedCallableContract(NamedTuple):
    """One effective callable's resolved contract and which branch matched it.

    ``signature_is_resident`` states whether ``[Capabilities]`` already
    carries this callable's signature, read from the same declarations that
    block reads -- :func:`tool_is_signed` for a tool, the owning Handle
    type's ``catalog_signed_methods`` for a Handle method. One reader answers it
    for every guide contributor, so no contributor decides for itself whether
    to repeat a contract the cached prefix already holds (GUIDE-DENSITY-002).
    """

    kind: CallableContractKind
    name: str
    signature: str
    description: str
    signature_is_resident: bool


def tool_is_signed(snapshot: ToolDocsSnapshot, tool: ToolSpec) -> bool:
    """Whether ``[Capabilities]`` states this Tool's signature.

    Read from declarations only: the owning module's ``ModuleTier`` for a
    contract or an overview module, otherwise the Tool's own ``ToolTier``. A
    Tool whose module has no documentation node is not rendered at all.
    """

    if tool.module:
        node = snapshot.module_nodes.get(tool.module)
        if node is None or node.tier is ModuleTier.OVERVIEW:
            return False
        if node.tier is ModuleTier.CONTRACT:
            return True
    return tool.tier is ToolTier.SIGNED


def resolve_callable_contract(
    snapshot: ToolDocsSnapshot,
    qualified_name: str,
) -> ResolvedCallableContract | None:
    """Resolve one effective tool or Handle method to signature and description."""
    normalized = qualified_name.strip()
    if not normalized:
        return None
    for tool in snapshot.tool_specs:
        if tool.qualified_name == normalized:
            return ResolvedCallableContract(
                CallableContractKind.MODULE_TOOL,
                tool.qualified_name,
                signature_with_inline_shapes(tool.signature, snapshot.shape_docs),
                tool.description,
                tool_is_signed(snapshot, tool),
            )
    handle_type, separator, method_name = normalized.rpartition(".")
    if not separator or not handle_type or not method_name:
        return None
    candidates = [
        (handle, method)
        for handle in snapshot.handle_specs
        if handle.handle_type == handle_type
        for method in handle.methods
        if method.name == method_name
    ]
    if len(candidates) != 1:
        return None
    handle, method = candidates[0]
    return ResolvedCallableContract(
        CallableContractKind.HANDLE_METHOD,
        method.name,
        signature_with_inline_shapes(method.signature, snapshot.shape_docs),
        method.description,
        method.name in handle.catalog_signed_methods,
    )


_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s")


def resolve_recorded_call_name(
    snapshot: ToolDocsSnapshot,
    tool_name: str,
) -> str | None:
    """Resolve a tracked ``ToolCallRecord.tool_name`` to its catalog call name.

    A Step's tracked call name
    (``StepError.invoked_name``, sourced from ``ToolCallRecord.tool_name``)
    equals the catalog ``qualified_name`` for a module-owned tool, but for a
    Handle method it is ``f"{visible_prefix}.{method_name}"`` --
    ``HandleSpec.visible_prefix`` (see ``handle.py:handle_tool_result_name``),
    an internal record name -- never the ``HandleType.method`` form
    ``[Capabilities]`` and :func:`resolve_callable_contract` expect. Left
    unresolved, every failed Handle-method call was misreported as "not a
    registered callable", because the recorded name matched no contract. The translation lives here, at render
    time, where the snapshot is available.

    A name that already resolves through :func:`resolve_callable_contract` is
    returned unchanged -- this covers every module-owned tool (whose recorded
    name already is its catalog name) and any Handle method already recorded
    in catalog form. Otherwise, every :class:`HandleSpec` in
    ``snapshot.handle_specs`` is checked for
    ``tool_name.startswith(f"{handle.visible_prefix}.")``; splitting on the
    last ``"."`` is not safe here because ``visible_prefix`` itself may carry
    dots, so the prefix match instead takes the entire remainder after the
    matched prefix as a candidate method name and confirms it is actually
    declared on that Handle type (via ``handle.methods``, which already
    includes the universal ``state`` method). The first Handle whose prefix
    matches and whose remainder names a declared method resolves as
    ``f"{handle.handle_type}.{method_name}"`` -- registration keeps
    ``visible_prefix`` values unique per Handle type (see
    ``app/plugin_host/registry.py``'s module-rooted-prefix check), so at most
    one Handle can match. ``None`` is returned when nothing matches: a
    genuinely unregistered name, or an ordinary Python bug that named no
    tracked call at all.
    """
    if resolve_callable_contract(snapshot, tool_name) is not None:
        return tool_name
    for handle in snapshot.handle_specs:
        prefix = f"{handle.visible_prefix}."
        if not tool_name.startswith(prefix):
            continue
        method_name = tool_name[len(prefix) :]
        if any(method.name == method_name for method in handle.methods):
            return f"{handle.handle_type}.{method_name}"
    return None


_PROTOCOL_METHOD_FIELDS = (
    "method",
    "send_method",
    "messages_method",
    "thread_method",
)


def _shape_texts(shape: ShapeDoc) -> list[str]:
    return [shape.summary, *(field.description for field in shape.fields)]


def _shape_from_texts(shape: ShapeDoc, texts: list[str]) -> ShapeDoc:
    summary, *field_texts = texts
    return shape.model_copy(
        update={
            "summary": summary,
            "fields": tuple(
                field.model_copy(update={"description": description})
                for field, description in zip(shape.fields, field_texts, strict=True)
            ),
        }
    )


def _tool_texts(spec: ToolSpec) -> list[str]:
    return [spec.description, spec.signature]


def _tool_from_texts(spec: ToolSpec, texts: list[str]) -> ToolSpec:
    description, signature = texts
    return spec.model_copy(
        update={"description": description, "signature": signature, "bounds": ()}
    )


def _handle_texts(spec: HandleSpec) -> list[str]:
    texts = [spec.description]
    for protocol in spec.protocols:
        for field_name in _PROTOCOL_METHOD_FIELDS:
            method = getattr(protocol, field_name, None)
            if isinstance(method, HandleMethodSpec):
                texts.append(method.description)
    texts.extend(method.description for method in spec.custom_methods)
    texts.extend(attribute.description for attribute in spec.attributes)
    texts.extend(description for _, description in spec.state.field_descriptions)
    return texts


def _handle_from_texts(spec: HandleSpec, texts: list[str]) -> HandleSpec:
    remaining = iter(texts)
    description = next(remaining)
    protocols = []
    for protocol in spec.protocols:
        updates: dict[str, HandleMethodSpec] = {}
        for field_name in _PROTOCOL_METHOD_FIELDS:
            method = getattr(protocol, field_name, None)
            if isinstance(method, HandleMethodSpec):
                updates[field_name] = method.model_copy(
                    update={"description": next(remaining)}
                )
        protocols.append(protocol.model_copy(update=updates) if updates else protocol)
    custom_methods = tuple(
        method.model_copy(update={"description": next(remaining)})
        for method in spec.custom_methods
    )
    attributes = tuple(
        attribute.model_copy(update={"description": next(remaining)})
        for attribute in spec.attributes
    )
    field_descriptions = tuple(
        (key, next(remaining)) for key, _ in spec.state.field_descriptions
    )
    return spec.model_copy(
        update={
            "description": description,
            "protocols": tuple(protocols),
            "custom_methods": custom_methods,
            "attributes": attributes,
            "state": spec.state.model_copy(
                update={"field_descriptions": field_descriptions}
            ),
        }
    )


def _fill_owner_texts(
    *,
    owner: str,
    bounds: tuple[DeclaredBound, ...],
    docs: ModuleDocs | None,
    shapes: list[ShapeDoc],
    tools: list[ToolSpec],
    handles: list[HandleSpec],
) -> tuple[ModuleDocs | None, list[ShapeDoc], list[ToolSpec], list[HandleSpec]]:
    texts: list[str] = []
    if docs is not None:
        texts.extend((docs.prompt_summary, docs.info_doc))
    for shape in shapes:
        texts.extend(_shape_texts(shape))
    for spec in tools:
        texts.extend(_tool_texts(spec))
    for spec in handles:
        texts.extend(_handle_texts(spec))
    if not bounds and not any("${" in item for item in texts):
        return docs, shapes, tools, handles
    filled = fill_bounds(texts, bounds, owner=owner)
    cursor = 0

    def take(count: int) -> list[str]:
        nonlocal cursor
        taken = list(filled[cursor : cursor + count])
        cursor += count
        return taken

    filled_docs = docs
    if docs is not None:
        prompt_summary, info_doc = take(2)
        filled_docs = docs.model_copy(
            update={
                "prompt_summary": prompt_summary,
                "info_doc": info_doc,
                "bounds": (),
            }
        )
    filled_shapes = [
        _shape_from_texts(shape, take(len(_shape_texts(shape)))) for shape in shapes
    ]
    filled_tools = [
        _tool_from_texts(spec, take(len(_tool_texts(spec)))) for spec in tools
    ]
    filled_handles = [
        _handle_from_texts(spec, take(len(_handle_texts(spec)))) for spec in handles
    ]
    return filled_docs, filled_shapes, filled_tools, filled_handles


def fill_snapshot_bounds(
    *,
    module_docs: dict[str, ModuleDocs],
    shape_docs: dict[str, ShapeDoc],
    module_shapes: Mapping[str, tuple[str, ...]],
    top_level_tool_shapes: Mapping[str, tuple[str, ...]],
    tool_specs: tuple[ToolSpec, ...],
    handle_specs: tuple[HandleSpec, ...],
    handle_modules: Mapping[str, str],
) -> tuple[
    dict[str, ModuleDocs],
    dict[str, ShapeDoc],
    tuple[ToolSpec, ...],
    tuple[HandleSpec, ...],
]:
    """Fill each module's (and each top-level tool's) declared bound placeholders."""

    filled_module_docs = dict(module_docs)
    filled_shapes = dict(shape_docs)
    filled_tools = {spec.qualified_name: spec for spec in tool_specs}
    filled_handles = {spec.handle_type: spec for spec in handle_specs}
    tools_by_module: dict[str, list[str]] = {}
    for spec in tool_specs:
        tools_by_module.setdefault(spec.module, []).append(spec.qualified_name)
    handles_by_module: dict[str, list[str]] = {}
    for spec in handle_specs:
        module_name = handle_modules.get(spec.handle_type, "")
        handles_by_module.setdefault(module_name, []).append(spec.handle_type)

    for module_name, docs in module_docs.items():
        shape_names = module_shapes.get(module_name, ())
        tool_names = tools_by_module.get(module_name, ())
        handle_types = handles_by_module.get(module_name, ())
        filled_docs, shapes, tools, handles = _fill_owner_texts(
            owner=module_name,
            bounds=docs.bounds,
            docs=docs,
            shapes=[
                filled_shapes[name] for name in shape_names if name in filled_shapes
            ],
            tools=[filled_tools[name] for name in tool_names],
            handles=[filled_handles[name] for name in handle_types],
        )
        if filled_docs is not None:
            filled_module_docs[module_name] = filled_docs
        for name, shape in zip(
            (name for name in shape_names if name in filled_shapes),
            shapes,
            strict=True,
        ):
            filled_shapes[name] = shape
        for spec in tools:
            filled_tools[spec.qualified_name] = spec
        for spec in handles:
            filled_handles[spec.handle_type] = spec

    for spec in tool_specs:
        if spec.module:
            continue
        shape_names = top_level_tool_shapes.get(spec.name, ())
        _docs, shapes, tools, _handles = _fill_owner_texts(
            owner=spec.qualified_name,
            bounds=spec.bounds,
            docs=None,
            shapes=[
                filled_shapes[name] for name in shape_names if name in filled_shapes
            ],
            tools=[filled_tools[spec.qualified_name]],
            handles=[],
        )
        for name, shape in zip(
            (name for name in shape_names if name in filled_shapes),
            shapes,
            strict=True,
        ):
            filled_shapes[name] = shape
        for filled_spec in tools:
            filled_tools[filled_spec.qualified_name] = filled_spec

    return (
        filled_module_docs,
        filled_shapes,
        tuple(filled_tools[spec.qualified_name] for spec in tool_specs),
        tuple(filled_handles[spec.handle_type] for spec in handle_specs),
    )


def parse_tool_docs_snapshot(
    raw: ToolDocsSnapshot | Mapping[str, Any] | None,
) -> ToolDocsSnapshot | None:
    if raw is None:
        return None
    if isinstance(raw, ToolDocsSnapshot):
        return raw
    return ToolDocsSnapshot.model_validate(raw)


__all__ = [
    "CallableContractKind",
    "ModuleNodeSnapshot",
    "ResolvedCallableContract",
    "ToolDocsSnapshot",
    "fill_snapshot_bounds",
    "parse_tool_docs_snapshot",
    "resolve_callable_contract",
    "resolve_recorded_call_name",
    "tool_is_signed",
]
