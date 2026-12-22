"""Serializable docs snapshot consumed by sandbox-side info rendering."""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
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
from perdura.primitive.text import clip_cell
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


_GUIDE_DESCRIPTION_FRAGMENT_MAX_LENGTH = 240
_SENTENCE_BOUNDARY = re.compile(r"(?<=[.!?])\s")


def _description_fragment(description: str) -> str:
    """Return a short, truthful fragment of a callable's description.

    Prefers the first sentence so the guide states what the result means, not
    only its bare signature. Falls back to a bounded prefix when the
    description has no sentence boundary within the length cap, so a guide
    never grows into a full multi-paragraph docstring.
    """
    normalized = " ".join(description.split())
    if not normalized:
        return ""
    boundary = _SENTENCE_BOUNDARY.search(normalized)
    fragment = normalized[: boundary.start()] if boundary else normalized
    if len(fragment) > _GUIDE_DESCRIPTION_FRAGMENT_MAX_LENGTH:
        fragment = clip_cell(fragment, _GUIDE_DESCRIPTION_FRAGMENT_MAX_LENGTH)
    return fragment


_CONTRACT_INTRODUCTION_BY_KIND: dict[CallableContractKind, str] = {
    # A module-owned callable is introduced as the call to make: its
    # signature is its own bound path, copyable exactly as shown.
    CallableContractKind.MODULE_TOOL: "Call",
    # A Handle method is introduced as a method to call on the Handle the
    # guide is about, never as a call on a receiver that does not exist
    # (CAP-012): the guide names the method, and the caller supplies the
    # Handle it already holds.
    CallableContractKind.HANDLE_METHOD: "Call on the Handle",
}


def render_callable_guide(
    snapshot: ToolDocsSnapshot,
    target: str,
    reason: str,
    *,
    name_only: bool = False,
) -> str | None:
    """Render one information-bearing Guide line from a canonical callable.

    States which kind of contract it names -- the call to make for a
    module-owned callable, a method to call on the Handle for a Handle
    method -- read from :func:`resolve_callable_contract`'s own matched
    branch rather than authored per contributor, so every guide contributor
    states the same fact the same way (CAP-012).

    ``name_only`` is the caller's statement that the callable's contract was
    already taught to this reader -- a Handle method the Task learned when the
    Handle's type first reached it (GTE-READY-001) -- so the line names the
    call and carries neither its signature nor its description fragment,
    whatever tier the callable's Handle type has.
    """
    normalized_reason = " ".join(reason.split())
    if not normalized_reason:
        return None
    contract = resolve_callable_contract(snapshot, target)
    if contract is None:
        return None
    introduction = _CONTRACT_INTRODUCTION_BY_KIND[contract.kind]
    # A signature [Capabilities] already carries sits in the cached prefix at
    # roughly a tenth of base input; repeating it here puts a second copy in
    # the volatile tail at full price and states nothing new. Only a callable
    # whose name stands alone in that block carries its contract here
    # (GUIDE-DENSITY-002).
    already_taught = name_only or contract.signature_is_resident
    disclosed = contract.name if already_taught else contract.signature
    call_text = f"{normalized_reason} {introduction}: {disclosed}"
    fragment = _description_fragment(contract.description)
    if already_taught or not fragment:
        return call_text
    return f"{call_text} -- {fragment}"


def render_next_call_guide(
    snapshot: ToolDocsSnapshot | None,
    target: str,
    reason: str,
    *,
    name_only: bool = False,
) -> tuple[str, ...]:
    """Render one guide item that names the next callable and its live signature.

    Yields nothing when the current view carries no docs snapshot or when the
    named callable is not registered, so a guide never points at a callable the
    agent cannot reach. ``name_only`` states the contract was already taught
    and names the call alone (see :func:`render_callable_guide`).
    """
    if snapshot is None:
        return ()
    rendered = render_callable_guide(snapshot, target, reason, name_only=name_only)
    if rendered is None:
        return ()
    return (rendered,)


def render_next_calls_guide(
    snapshot: ToolDocsSnapshot | None,
    reason: str,
    targets: Sequence[str],
    *,
    receiver: str | None = None,
    disclose_resident_signatures: bool = False,
) -> tuple[str, ...]:
    """Render one guide line naming every resolvable call for one reason.

    MBX-009, GUIDE-DENSITY-001: one reason per guide line, and that line
    names every call that fits on it rather than one call per line. A
    contributor with several candidates calls this instead of looping over
    :func:`render_next_call_guide`, so the reason text is rendered once and
    every resolvable call is listed after it.

    ``reason`` is normalized exactly as :func:`render_callable_guide` does
    (collapsed whitespace); an empty result after normalization, ``snapshot``
    being ``None``, or an empty ``targets`` all yield ``()`` -- the same "a
    guide never points at nothing" discipline every renderer in this module
    keeps.

    Each entry of ``targets`` is resolved through :func:`resolve_callable_contract`.
    A target that resolves to no contract is silently dropped -- never
    raised -- because a guide must never name a call the kernel does not
    actually admit; MBX-009 requires the calls a guide names to be exactly
    those the kernel admits at that moment, so a stale or mistaken candidate
    is dropped rather than surfaced as broken text. When nothing resolves,
    the line itself is not emitted (an empty tuple), matching the intent's
    "a contributor whose fact determines no call returns nothing."

    ``receiver`` is the optional clause naming who or what this guide is for
    -- a WorkItem by goal or a Handle by public address, exactly as the
    calling contributor already phrases it (this function does not know the
    difference between the two; it only inserts the string it is given).
    When given, it is inserted as ``" For {receiver}:"`` right after the
    reason; when omitted, the reason is followed by a bare ``":"``. Either
    way, the introduction (``"Call"`` for a module tool, ``"Call on the
    Handle"`` for a Handle method) is stated exactly once, using the first
    resolved target's kind -- module tools and Handle methods are never
    mixed within one real guide's candidate set in practice, so this is a
    defensible simplification rather than a per-call repeat. Every resolved
    call's disclosed form (its full signature when
    ``disclose_resident_signatures`` is true -- first-reach, where ``[Capabilities]`` is
    a name list -- otherwise the bare name when ``signature_is_resident``, else the full
    signature) is then joined with ``"; "``. No per-call description fragment is
    repeated here: the reason already states why, so the line stays to names and
    signatures only.
    """
    normalized_reason = " ".join(reason.split())
    if not normalized_reason or snapshot is None or not targets:
        return ()
    resolved: list[ResolvedCallableContract] = []
    for target in targets:
        contract = resolve_callable_contract(snapshot, target)
        if contract is not None:
            resolved.append(contract)
    if not resolved:
        return ()
    introduction = _CONTRACT_INTRODUCTION_BY_KIND[resolved[0].kind]
    disclosed_calls = [
        contract.signature
        if disclose_resident_signatures or not contract.signature_is_resident
        else contract.name
        for contract in resolved
    ]
    joined_calls = "; ".join(disclosed_calls)
    receiver_clause = f" For {receiver}:" if receiver else ":"
    return (f"{normalized_reason}{receiver_clause} {introduction}: {joined_calls}",)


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
    unresolved, every failed Handle-method call was misreported by
    ``step_failure_guide.py`` as "not a registered callable", because the
    recorded name matched no contract. ``process_ipc.py``'s
    ``_invoked_name_at_line`` has no ``ToolDocsSnapshot`` and cannot do this
    translation itself; it lives here, at render time, where the snapshot is
    available.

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


def _dotted_attribute_chain(node: ast.expr) -> str | None:
    """Unwind a chain of ``ast.Attribute`` nodes down to its base name.

    ``work.create`` parses as nested ``Attribute(Attribute(Name))``; this
    walks that chain and joins it back into ``"work.create"``. Returns
    ``None`` the moment the chain does not bottom out in a plain ``ast.Name``
    -- a call, a subscript, or any other non-literal base is not a call target
    this static walk can name.
    """
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def canonical_code_attribute_call_targets(canonical_code: str) -> tuple[str, ...]:
    """Every literal dotted attribute-call target in source order.

    REJECTION-CONTRACT-004's reference set: a static walk of parsed
    ``canonical_code`` for attribute-call targets written literally in source
    -- ``module.operation(...)`` and ``module.submodule.operation(...)`` alike,
    matching a registered :class:`ToolSpec`'s ``qualified_name`` shape however
    many dotted parts it has -- deduplicated by first occurrence. A call
    assembled dynamically -- ``getattr`` and equivalents, a computed attribute
    name, or any call whose own target does not bottom out in a plain
    ``ast.Name`` (see :func:`_dotted_attribute_chain`) -- is out of scope and
    contributes nothing: this walk sees only syntax, never a runtime binding.
    A ``canonical_code`` that fails to parse (should not happen for an
    already-executed Step, but this walk makes no assumption about its
    caller) yields no targets rather than raising.
    """
    try:
        tree = ast.parse(canonical_code)
    except SyntaxError:
        return ()
    targets: list[str] = []
    seen: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        qualified = _dotted_attribute_chain(node.func)
        if qualified is None or qualified in seen:
            continue
        seen.add(qualified)
        targets.append(qualified)
    return tuple(targets)


_UNDISCLOSED_REFERENCE_REASON = "Also referenced in this Step's code:"


def undisclosed_reference_guides(
    referenced_targets: Sequence[str],
    snapshot: ToolDocsSnapshot | None,
    *,
    resident: frozenset[str] = frozenset(),
    exclude: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    """REJECTION-CONTRACT-004: every other referenced callable's contract.

    Renders the contract of every target in ``referenced_targets`` that
    resolves against ``snapshot`` and is named in neither ``resident``
    (already stated in the resident capability block) nor ``exclude``
    (typically the one callable REJECTION-CONTRACT-001/002 already named for
    this same rejection, so it is not repeated a second time in one message).

    The targets are the reference set
    :func:`canonical_code_attribute_call_targets` derives from the Step's own
    ``canonical_code``. They are taken as an argument rather than walked here
    because the walk runs where ``canonical_code`` is in hand -- the sandbox
    result boundary, beside the ``invoked_name`` derivation -- and the bounded
    names it produced travel on the Step's terminal fact. Passing the code
    itself this far would put an unbounded string on every failure fact and
    duplicate ``StepExecutionRecord.canonical_code``.

    Stateless by design, per the amendment recorded against this clause: no
    memory of what an earlier Step's rejection already disclosed is consulted
    or kept. Repeating a contract the Agent has already seen is cheap: the
    alternative -- tracking per-Task disclosure across Steps to avoid a
    repeat -- is a new authority the pure guide pipeline does not have and
    this clause does not ask for. One rejection therefore teaches every
    undisclosed contract that Step's code referenced, in one shot, every time
    it is refused.

    Returns nothing when ``snapshot`` is ``None``, the same discipline
    :func:`render_next_call_guide` applies: never fabricate a contract from no
    live snapshot.
    """
    if snapshot is None:
        return ()
    rendered: list[str] = []
    for target in referenced_targets:
        if target in resident or target in exclude:
            continue
        guide = render_callable_guide(snapshot, target, _UNDISCLOSED_REFERENCE_REASON)
        if guide is not None:
            rendered.append(guide)
    return tuple(rendered)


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
    "canonical_code_attribute_call_targets",
    "fill_snapshot_bounds",
    "parse_tool_docs_snapshot",
    "render_callable_guide",
    "render_next_call_guide",
    "render_next_calls_guide",
    "resolve_callable_contract",
    "resolve_recorded_call_name",
    "tool_is_signed",
    "undisclosed_reference_guides",
]
