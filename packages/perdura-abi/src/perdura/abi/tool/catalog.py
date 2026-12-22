"""Application owner for agent-facing tool signature catalogs.

Tool and handle signatures shown in the prompt and in ``man()`` are derived
here from the registered ``ToolSpec`` / ``HandleMethodSpec`` contracts, never
hand-written. ``ModuleDocs`` carries only the prose a contract cannot express
(prompt summary and fallback guidance); this module renders the signatures that sit
beside it, so a module's callable surface has exactly one authoritative source.

Architecture boundary: docs/architecture/agent-visible-tool-surfaces.md. This
module renders contract surfaces only; it must not infer tool-result notice
ownership, meta/data boundaries, or data-plane state.

Design rules for public signatures:

- a module-owned or top-level Tool signature is the call to make, kept
  verbatim (``await`` for an asynchronous call, no prefix for a synchronous
  pure constructor)
- a Handle method signature is a ``def``/``async def`` method declaration
  carrying no receiver -- the Handle's own variable is the Agent's to name
- keep return types visible in the signature line
- keep signatures directly callable from one read instead of hiding payload
  structure behind local project type names
- expand first-call structural fragments such as ``InputField`` and
  ``ChoiceOption`` inline when they participate in public payload construction
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentCapabilityMemberKind,
)
from perdura.abi.tool.documentation_snapshot import (
    AbsentModule,
    AbsentModuleReason,
    ModuleNodeSnapshot,
    ToolDocsSnapshot,
    tool_is_signed,
)
from perdura.abi.tool.module_documentation import ModuleDocs, display_signature
from perdura.abi.tool.projection_shape import handle_state_shape_name
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    shape_definition_lines,
    signature_with_inline_shapes,
)
from perdura.abi.tool.specification import (
    HandleAttributeSpec,
    HandleSpec,
    ModuleTier,
    ToolSpec,
)


def _module_tool_specs(snapshot: ToolDocsSnapshot, module: str) -> list[ToolSpec]:
    return sorted(
        (spec for spec in snapshot.tool_specs if spec.module == module),
        key=lambda spec: spec.name,
    )


def reachable_handle_specs(
    root_handle_types: Sequence[str],
    spec_for_type: Callable[[str], HandleSpec | None],
) -> list[HandleSpec]:
    """Handle specs reachable from roots via method and attribute Handle edges.

    A module owns the handles its tools return, plus the handles those handles'
    methods or pure attributes produce, so the catalog lists every
    method an agent can reach from the module's entrypoints. ``spec_for_type``
    answers ``None`` for a type it does not declare; that type is skipped. The
    catalog passes its snapshot's specs; the sandbox passes its declared
    Handle-class registry, so both walk the same edges.
    """
    seen: set[str] = set()
    ordered: list[HandleSpec] = []
    frontier = list(root_handle_types)
    while frontier:
        handle_type = frontier.pop(0)
        if handle_type in seen:
            continue
        seen.add(handle_type)
        spec = spec_for_type(handle_type)
        if spec is None:
            continue
        ordered.append(spec)
        frontier.extend(attribute.return_handle_type for attribute in spec.attributes)
        frontier.extend(
            method.return_handle_type
            for method in spec.methods
            if method.return_handle_type
        )
    return ordered


def _reachable_handle_specs(
    snapshot: ToolDocsSnapshot,
    root_handle_types: list[str],
) -> list[HandleSpec]:
    spec_by_type = {spec.handle_type: spec for spec in snapshot.handle_specs}
    return reachable_handle_specs(root_handle_types, spec_by_type.get)


def _agent_description(description: str) -> str:
    """The whole description an Agent reads, with each paragraph on one line.

    A blank line does not hide the rest. ``man('module')`` and the resident
    catalog both show this text, so one module page is the contract.
    """

    stripped = description.strip()
    if not stripped:
        return ""
    paragraphs = [
        " ".join(part.split()) for part in stripped.split("\n\n") if part.strip()
    ]
    return "\n".join(paragraphs)


def _first_paragraph(description: str) -> str:
    """Return the author's own first paragraph, whitespace-normalized.

    A blank line (``\\n\\n``) is the paragraph boundary, found on the raw
    text before any whitespace collapsing -- collapsing first would erase
    the boundary this function exists to find. The prior first-sentence
    boundary silently dropped a tool's second sentence even when the author
    wrote it as part of one continuous summary paragraph (e.g. `file.show`'s
    "It is also the only way to see images and PDFs.", split from its
    opening sentence only by punctuation, not by a blank line); a
    description with no blank line at all -- most single-sentence
    descriptions -- is unaffected and returns in full, as before.

    This never truncates. The Agent-visible catalog uses ``_agent_description``,
    which keeps every paragraph.
    """
    stripped = description.strip()
    if not stripped:
        return ""
    first, _, _ = stripped.partition("\n\n")
    return " ".join(first.split())


first_paragraph = _first_paragraph


def _tool_member(tool: ToolSpec, *, signed: bool) -> AgentCapabilityMember:
    """One available call in the compact index, signed from its contract.

    A Tool its tier signs carries what it does beside its signature, as
    `man()` does, so its first use needs no lookup.
    """
    return AgentCapabilityMember(
        kind=AgentCapabilityMemberKind.TOOL,
        name=tool.name,
        signature=display_signature(tool.signature),
        description=_agent_description(tool.description) if signed else None,
        catalog_signed=signed,
    )


def attribute_capabilities(handle: HandleSpec) -> tuple[AgentCapabilityMember, ...]:
    return tuple(
        AgentCapabilityMember(
            kind=AgentCapabilityMemberKind.ATTRIBUTE,
            name=item.name,
            signature=item.signature,
            description=_agent_description(item.description),
        )
        for item in handle.attributes
    )


def _leaf_visible_modules(snapshot: ToolDocsSnapshot) -> set[str]:
    """Documented modules with an available Tool or registered receiver entry."""
    owners = _handle_modules(snapshot)
    return {
        module_name
        for module_name in snapshot.module_nodes
        if snapshot.module_docs.get(module_name) is not None
        and (
            any(spec.module == module_name for spec in snapshot.tool_specs)
            or any(
                owners.get(spec.handle_type) == module_name
                for spec in snapshot.handle_specs
            )
        )
    }


def included_module_names(snapshot: ToolDocsSnapshot) -> set[str]:
    """Available modules plus each ancestor needed to retain their tree."""
    snapshot = receiver_module_snapshot(snapshot)
    included = set(_leaf_visible_modules(snapshot))
    for module_name in tuple(included):
        node = snapshot.module_nodes.get(module_name)
        parent_name = node.parent_full_name if node is not None else ""
        while parent_name and parent_name not in included:
            included.add(parent_name)
            parent_node = snapshot.module_nodes.get(parent_name)
            parent_name = (
                parent_node.parent_full_name if parent_node is not None else ""
            )
    return included


def _module_order_key(module_order: Sequence[str]) -> dict[str, int]:
    return {name: index for index, name in enumerate(module_order)}


def _shared_method_names(
    handle: HandleSpec, spec_by_type: Mapping[str, HandleSpec]
) -> tuple[str | None, frozenset[str]]:
    """The Handle type this one shares methods with, and the names it shares.

    ``HandleSpec.contract_shared_with`` names the candidate; a method is
    shared when the named type declares a method of the same name. Only the
    name is compared: the catalog lists names, and ``man()`` reads each
    type's own signature.
    """

    target_name = handle.contract_shared_with
    target = spec_by_type.get(target_name) if target_name else None
    if target is None:
        return None, frozenset()
    target_methods = {method.name for method in target.methods}
    return target_name, frozenset(
        method.name
        for method in handle.methods
        if method.name != "state" and method.name in target_methods
    )


def _signed_handle_members(
    handle: HandleSpec,
    shape_docs: Mapping[str, ShapeDoc],
    *,
    spec_by_type: Mapping[str, HandleSpec] | None = None,
) -> tuple[AgentCapabilityMember, ...]:
    """Every available method and attribute of one Handle, each signed.

    The signature stays on the member for ``man()``, the info index's
    structured rows and the Dashboard; the folded catalog prints it, with the
    description, only for a method ``HandleSpec.catalog_signed_methods``
    names. A method the Handle shares with ``contract_shared_with`` carries
    that type's name in ``shared_with``.
    """
    shared_target, shared_names = _shared_method_names(handle, spec_by_type or {})
    signed_names = frozenset(handle.catalog_signed_methods)
    methods = tuple(
        AgentCapabilityMember(
            kind=AgentCapabilityMemberKind.METHOD,
            name=method.name,
            signature=signature_with_inline_shapes(method.signature, shape_docs),
            description=(
                _agent_description(method.description)
                if method.name in signed_names
                else None
            ),
            shared_with=shared_target if method.name in shared_names else None,
            catalog_signed=method.name in signed_names,
        )
        for method in handle.methods
    ) + attribute_capabilities(handle)
    state = shape_docs.get(handle_state_shape_name(handle.handle_type))
    owned = _handle_owned_shapes(shape_docs, handle.handle_type)
    if state is not None and any(
        shape.name in (member.signature or "") for member in methods for shape in owned
    ):
        return (
            AgentCapabilityMember(
                kind=AgentCapabilityMemberKind.SHAPE,
                name=state.name,
                signature="\n".join(
                    handle_state_definition_lines(shape_docs, handle.handle_type)
                ),
            ),
            *methods,
        )
    return methods


def _handle_owned_shapes(
    shape_docs: Mapping[str, ShapeDoc],
    handle_type: str,
) -> tuple[ShapeDoc, ...]:
    """A Handle's state Shape, then each Shape that extends it, by name."""

    state = shape_docs.get(handle_state_shape_name(handle_type))
    if state is None or state.handle_state_of != handle_type:
        return ()
    extensions = sorted(
        (
            shape
            for shape in shape_docs.values()
            if shape.handle_state_of == handle_type and shape.extends == state.name
        ),
        key=lambda shape: shape.name,
    )
    return (state, *extensions)


def handle_state_definition_lines(
    shape_docs: Mapping[str, ShapeDoc],
    handle_type: str,
) -> tuple[str, ...]:
    """The lines a Handle block defines its state Shape and its extensions with."""

    return tuple(
        line
        for shape in _handle_owned_shapes(shape_docs, handle_type)
        for line in shape_definition_lines(shape)
    )


# These receivers enter through me or Mailbox rather than a module Tool.
# Their roots are declared here; their returned Handle families are walked by
# the same registry edges as every Tool-returned family.
_RECEIVER_MODULES = {
    "ChannelHandle": "comms",
    "CommunicationMessageHandle": "comms",
    "PackagesHandle": "packages",
}
_ME_BINDINGS = {
    "dashboard": ("comms", "ChannelHandle"),
    "parent": ("comms", "ChannelHandle"),
    "context": ("agents", "AgentHandle"),
    "packages": ("packages", "PackagesHandle"),
}


def _handle_modules(snapshot: ToolDocsSnapshot) -> dict[str, str]:
    """Each registered type's module, including receiver-only entry families."""
    owners = {
        reached.handle_type: module
        for root, module in _RECEIVER_MODULES.items()
        for reached in _reachable_handle_specs(snapshot, [root])
    }
    for handle in snapshot.handle_specs:
        declared = max(
            (
                name
                for name in snapshot.module_nodes
                if handle.visible_prefix == name
                or handle.visible_prefix.startswith(f"{name}.")
            ),
            key=len,
            default=None,
        )
        if handle.handle_type in _RECEIVER_MODULES:
            owners[handle.handle_type] = _RECEIVER_MODULES[handle.handle_type]
        elif declared is not None:
            owners[handle.handle_type] = declared
        else:
            owners.setdefault(
                handle.handle_type, handle.visible_prefix.partition(".")[0]
            )
    return owners


def receiver_module_snapshot(snapshot: ToolDocsSnapshot) -> ToolDocsSnapshot:
    """Include modules whose entry is a receiver instead of a Tool."""
    nodes = dict(snapshot.module_nodes)
    docs = dict(snapshot.module_docs)
    for module in _handle_modules(snapshot).values():
        nodes.setdefault(
            module, ModuleNodeSnapshot(full_name=module, tier=ModuleTier.STANDARD)
        )
        summary = (
            "Install, list and remove Python packages in this Context's "
            "environment through me.packages; import a package once its "
            "install Handle is ready."
            if module == "packages"
            else ""
        )
        docs.setdefault(module, ModuleDocs(prompt_summary=summary))
    return snapshot.model_copy(update={"module_nodes": nodes, "module_docs": docs})


def _module_handle_roots(
    snapshot: ToolDocsSnapshot, module: str, owners: Mapping[str, str]
) -> list[str]:
    return [
        *[
            tool.handle_type
            for tool in _module_tool_specs(snapshot, module)
            if tool.handle_type
        ],
        *[root for root, owner in _RECEIVER_MODULES.items() if owner == module],
        *[
            spec.handle_type
            for spec in sorted(
                snapshot.handle_specs,
                key=lambda item: (
                    item.contract_shared_with is not None,
                    item.handle_type,
                ),
            )
            if owners.get(spec.handle_type) == module
        ],
    ]


def _module_tree_capabilities(
    snapshot: ToolDocsSnapshot,
    included_module_names: set[str],
    module_order: Sequence[str],
    spec_by_type: Mapping[str, HandleSpec],
    emitted_handles: set[str],
) -> list[AgentCapability]:
    """The module tree, each reachable Handle type stated once, under its module."""
    receiver_owners = _handle_modules(snapshot)
    children: dict[str, list[str]] = {}
    roots = []
    for name in included_module_names:
        parent = snapshot.module_nodes[name].parent_full_name
        if parent in included_module_names:
            children.setdefault(parent, []).append(name)
        else:
            roots.append(name)
    order = _module_order_key(module_order)
    roots.sort(key=lambda name: (order.get(name, len(order)), name))
    capabilities: list[AgentCapability] = []

    def visit(name: str, parent: str | None) -> None:
        tools = _module_tool_specs(snapshot, name)
        handles = _reachable_handle_specs(
            snapshot, _module_handle_roots(snapshot, name, receiver_owners)
        )
        members = tuple(
            _tool_member(tool, signed=tool_is_signed(snapshot, tool)) for tool in tools
        )
        for handle in handles:
            if handle.handle_type in emitted_handles or (
                handle.handle_type in receiver_owners
                and receiver_owners[handle.handle_type] != name
            ):
                continue
            emitted_handles.add(handle.handle_type)
            members += (
                AgentCapabilityMember(
                    kind=AgentCapabilityMemberKind.HANDLE,
                    name=handle.handle_type,
                    members=_signed_handle_members(
                        handle,
                        snapshot.shape_docs,
                        spec_by_type=spec_by_type,
                    ),
                ),
            )
        docs = snapshot.module_docs.get(name)
        capabilities.append(
            AgentCapability(
                kind="module",
                name=name,
                description=docs.prompt_summary if docs else "",
                members=members,
                parent=parent,
            )
        )
        for child in sorted(children.get(name, ())):
            visit(child, name)

    for name in roots:
        visit(name, None)
    return capabilities


def _expanded(signature: str | None, shape_docs: Mapping[str, ShapeDoc]) -> str | None:
    if signature is None:
        return None
    return signature_with_inline_shapes(signature, shape_docs)


def _expand_returned_shapes(
    capabilities: Sequence[AgentCapability],
    shape_docs: Mapping[str, ShapeDoc],
) -> tuple[AgentCapability, ...]:
    """Write every returned Shape in a projected signature as its inline dict.

    The projection is built from authored signatures; this one pass is what
    makes the resident Core signatures and the Dashboard's structured
    capability signatures read the same text ``man()`` prints.
    """

    return tuple(
        capability.model_copy(
            update={
                "signature": _expanded(capability.signature, shape_docs),
                "members": tuple(
                    _expanded_member(member, shape_docs)
                    for member in capability.members
                ),
            }
        )
        for capability in capabilities
    )


def _expanded_member(
    member: AgentCapabilityMember,
    shape_docs: Mapping[str, ShapeDoc],
) -> AgentCapabilityMember:
    if member.kind is AgentCapabilityMemberKind.SHAPE:
        return member
    return member.model_copy(
        update={
            "signature": _expanded(member.signature, shape_docs),
            "members": tuple(
                _expanded_member(nested, shape_docs) for nested in member.members
            ),
        }
    )


def project_callable_capabilities(
    snapshot: ToolDocsSnapshot, module_order: Sequence[str] = ()
) -> tuple[AgentCapability, ...]:
    """The one role-filtered projection the static catalog and info index fold."""
    snapshot = receiver_module_snapshot(snapshot)
    spec_by_type = {spec.handle_type: spec for spec in snapshot.handle_specs}
    emitted: set[str] = set()
    primitives = tuple(
        AgentCapability(
            kind="primitive",
            name=tool.name,
            signature=display_signature(tool.signature),
            description=_agent_description(tool.description),
        )
        for tool in sorted(snapshot.tool_specs, key=lambda tool: tool.name)
        if not tool.module
    )
    modules = _module_tree_capabilities(
        snapshot, included_module_names(snapshot), module_order, spec_by_type, emitted
    )
    bindings = tuple(
        AgentCapability(
            kind="binding",
            name=f"me.{name}",
            description=f"{module}.{handle_type}"
            + (" | None" if name == "parent" else ""),
        )
        for name, (module, handle_type) in _ME_BINDINGS.items()
        if handle_type in spec_by_type
    )
    absent = tuple(
        AgentCapability(
            kind="module",
            name=name,
            state=ABSENT_MODULE_STATE,
            description=absent_module_statement(absence),
        )
        for name, absence in sorted(snapshot.absent_modules.items())
    )
    return _expand_returned_shapes(
        (*primitives, *bindings, *modules, *absent), snapshot.shape_docs
    )


ABSENT_MODULE_STATE = "unavailable"
"""The ``AgentCapability.state`` of a module this Host does not offer."""


def absent_module_statement(absence: AbsentModule) -> str:
    """What the Agent reads about an absent module: the fact and who can change it."""

    if absence.reason is AbsentModuleReason.NOT_INSTALLED:
        return (
            "not installed on this Host; the person installs it with "
            f"{absence.installation}"
        )
    raise AssertionError(absence.reason)


def absent_name_statement(name: str, instead: str) -> str:
    """What the Agent reads about a Tool this process does not have."""

    return f"{name} is not available to code. {instead}"


def static_catalog_named_handle_methods(
    snapshot: ToolDocsSnapshot,
) -> Mapping[str, frozenset[str]]:
    """The Handle methods the static catalog names, by Handle type.

    The folded catalog names every available method of every Handle type it
    states, ambient or under a module, and leaves each signature to
    ``man()``. Read from projection membership, so a type the catalog does
    not state names nothing here. The universal ``state`` method is a
    member.
    """

    named: dict[str, frozenset[str]] = {}
    for capability in project_callable_capabilities(snapshot):
        for owner in _handle_owners(capability):
            names = frozenset(
                member.name
                for member in owner.members
                if member.kind is AgentCapabilityMemberKind.METHOD
            )
            if names:
                named[owner.name] = names
    return named


def resident_callable_names(snapshot: ToolDocsSnapshot) -> frozenset[str]:
    """Qualified names whose complete contract the resident block already states.

    Read from :func:`project_callable_capabilities` -- the sole projection the
    resident capability block renders. The catalog prints the signature of a
    primitive and of a module Tool its tier signs; any other module Tool is
    named there and its contract is read with ``man()``, so it is not
    resident.

    Handle methods are deliberately absent. A Handle method is written in Agent
    code against a local variable (``invocation.wait()``), so a static walk of
    that code never produces the ``HandleType.method`` spelling this set would
    have to carry for a comparison to ever match. Nothing is lost by omitting
    what cannot be compared.
    """
    resident: set[str] = set()
    for capability in project_callable_capabilities(snapshot):
        if capability.kind == "primitive" and capability.signature is not None:
            resident.add(capability.name)
        elif capability.kind == "module":
            resident.update(
                f"{capability.name}.{member.name}"
                for member in capability.members
                if member.kind is AgentCapabilityMemberKind.TOOL
                and member.catalog_signed
            )
    return frozenset(resident)


def _handle_name_lines(
    owner: AgentCapability | AgentCapabilityMember,
    names_by_type: Mapping[str, tuple[str, ...]],
    printed: frozenset[str] = frozenset(),
) -> str:
    """One Handle type's method and attribute names, folded on a shared type.

    A type that shares methods with another states that type's methods by
    name, any it lacks, and then only the names that are its own. A method
    in ``printed`` is written with its signature beneath and not named here.
    The preamble states ``state`` for all Handles instead of repeating it.
    """

    listed = [
        member
        for member in owner.members
        if member.kind
        in (AgentCapabilityMemberKind.METHOD, AgentCapabilityMemberKind.ATTRIBUTE)
        and member.name not in printed
        and member.name != "state"
    ]
    targets = {member.shared_with for member in listed if member.shared_with}
    target = next(iter(targets)) if len(targets) == 1 else None
    target_names = names_by_type.get(target) if target is not None else None
    if target is None or target_names is None:
        return ", ".join(member.name for member in listed)
    available = {member.name for member in listed}
    missing = [
        name
        for name in target_names
        if name not in available and name not in printed and name != "state"
    ]
    own = [member.name for member in listed if member.name not in target_names]
    text = f"{target}'s methods"
    if missing:
        text += f" except {', '.join(missing)}"
    if own:
        text += f", and {', '.join(own)}"
    return text


def _handle_owners(
    capability: AgentCapability,
) -> tuple[AgentCapability | AgentCapabilityMember, ...]:
    """Every Handle type one capability states: itself, and its HANDLE members."""

    nested = tuple(
        member
        for member in capability.members
        if member.kind is AgentCapabilityMemberKind.HANDLE
    )
    return ((capability,) if capability.kind == "handle" else ()) + nested


def _shared_type(owner: AgentCapability | AgentCapabilityMember) -> str | None:
    targets = {member.shared_with for member in owner.members if member.shared_with}
    return next(iter(targets)) if len(targets) == 1 else None


def render_capability_catalog(
    capabilities: Sequence[AgentCapability],
) -> tuple[str, ...]:
    """The folded catalog: names by module and Handle type, signatures in ``man()``.

    The one rendering of :func:`project_callable_capabilities` that both the
    static ``[Capabilities]`` block and the unqualified ``man()`` index print.
    A primitive keeps its description and signature. A me binding points to
    its module's Handle type. A module states its summary and Tools, its
    submodules, then its Handle types and methods. Every Handle type is
    stated once.

    A Tool or method the projection marks ``catalog_signed`` is written
    beneath its owner as its signature and description instead of a name.
    Each signature is written once: a signed method whose signature and
    description an earlier entry already wrote stays a name.
    """

    names_by_type: dict[str, tuple[str, ...]] = {}
    for capability in capabilities:
        for owner in _handle_owners(capability):
            names_by_type[owner.name] = tuple(
                member.name
                for member in owner.members
                if member.kind is AgentCapabilityMemberKind.METHOD
            )
    ambient = {
        capability.name: capability
        for capability in capabilities
        if capability.kind == "handle"
    }
    nested: dict[str, list[AgentCapability]] = {}
    for handle in ambient.values():
        target = _shared_type(handle)
        if target is not None and target in ambient and target != handle.name:
            nested.setdefault(target, []).append(handle)
    nested_names = {handle.name for group in nested.values() for handle in group}
    written: set[tuple[str, str]] = set()

    def described(kind: str, name: str, description: str) -> str:
        return f"{kind} {name}" + (f": {description}" if description else "")

    def signed_members(
        owner: AgentCapability | AgentCapabilityMember,
        kind: AgentCapabilityMemberKind,
    ) -> list[AgentCapabilityMember]:
        """The signed members of ``owner`` this rendering writes out, once each."""

        chosen: list[AgentCapabilityMember] = []
        for member in owner.members:
            if member.kind is not kind or not member.catalog_signed:
                continue
            text = (member.signature or "", member.description or "")
            if text in written:
                continue
            written.add(text)
            chosen.append(member)
        return chosen

    def contract_rows(
        members: Sequence[AgentCapabilityMember], indent: str
    ) -> list[str]:
        rows: list[str] = []
        for member in members:
            rows.append(f"{indent}{member.signature}")
            rows.extend(
                f"{indent}  {line}" for line in (member.description or "").splitlines()
            )
        return rows

    def type_rows(
        owner: AgentCapability | AgentCapabilityMember,
        indent: str,
        *,
        labelled: bool,
    ) -> list[str]:
        """A Handle type's names, then its signed methods beneath them.

        A type a module introduces is labelled ``Type: names``; an ambient
        type's names follow its ``handle`` line unlabelled.
        """

        signed = signed_members(owner, AgentCapabilityMemberKind.METHOD)
        names = _handle_name_lines(
            owner, names_by_type, frozenset(member.name for member in signed)
        )
        rows: list[str] = []
        if labelled:
            rows.append(f"{indent}{owner.name}" + (f": {names}" if names else ""))
        elif names:
            rows.append(f"{indent}{names}")
        inner = f"{indent}  " if labelled else indent
        rows.extend(
            f"{inner}{line}"
            for member in owner.members
            if member.kind is AgentCapabilityMemberKind.SHAPE
            and any(member.name in (method.signature or "") for method in signed)
            for line in (member.signature or "").splitlines()
        )
        rows.extend(contract_rows(signed, inner))
        return rows

    def handle_rows(handle: AgentCapability, indent: str) -> list[str]:
        rows = [f"{indent}{described('handle', handle.name, handle.description)}"]
        rows.extend(type_rows(handle, f"{indent}  ", labelled=False))
        for member in handle.members:
            if member.kind is AgentCapabilityMemberKind.HANDLE:
                rows.extend(type_rows(member, f"{indent}  ", labelled=True))
        for sharer in nested.get(handle.name, ()):
            rows.extend(handle_rows(sharer, f"{indent}  "))
        return rows

    depths: dict[str, int] = {}
    bindings_started = False
    pending_types: list[tuple[int, AgentCapability]] = []
    rows: list[str] = []
    for capability in capabilities:
        if capability.kind == "primitive":
            rows.append(described("primitive", capability.name, capability.description))
            if capability.signature:
                rows.append(f"  {capability.signature}")
        elif capability.kind == "binding":
            if not bindings_started:
                rows.append("me bindings")
                bindings_started = True
            rows.append(f"  {capability.name} → {capability.description}")
        elif capability.kind == "handle":
            if capability.name not in nested_names:
                rows.extend(handle_rows(capability, ""))
        elif capability.kind == "module":
            depth = (
                depths[capability.parent] + 1
                if capability.parent is not None and capability.parent in depths
                else 0
            )
            while pending_types and pending_types[-1][0] >= depth:
                owner_depth, owner = pending_types.pop()
                for member in owner.members:
                    if member.kind is AgentCapabilityMemberKind.HANDLE:
                        rows.extend(
                            type_rows(member, "  " * (owner_depth + 1), labelled=True)
                        )
            depths[capability.name] = depth
            indent = "  " * depth
            label = (
                f"{capability.name} ({capability.state})"
                if capability.state == ABSENT_MODULE_STATE
                else capability.name
            )
            rows.append(f"{indent}{described('module', label, capability.description)}")
            tools = [
                member.name
                for member in capability.members
                if member.kind is AgentCapabilityMemberKind.TOOL
                and not member.catalog_signed
            ]
            if tools:
                rows.append(f"{indent}  {', '.join(tools)}")
            rows.extend(
                contract_rows(
                    signed_members(capability, AgentCapabilityMemberKind.TOOL),
                    f"{indent}  ",
                )
            )
            pending_types.append((depth, capability))
    while pending_types:
        owner_depth, owner = pending_types.pop()
        for member in owner.members:
            if member.kind is AgentCapabilityMemberKind.HANDLE:
                rows.extend(type_rows(member, "  " * (owner_depth + 1), labelled=True))
    return tuple(rows)


def _member_top_level_tool_specs(
    snapshot: ToolDocsSnapshot,
    module: str,
    already_covered: frozenset[str],
) -> list[ToolSpec]:
    """Bare top-level tools attached to ``module`` for doc-tree purposes only.

    These are tools such as ``man``/``suspend`` that stay bound as bare
    sandbox names (``spec.module == ""``) but are declared as members of a
    module node via ``doc_parent_module_name`` for ``man(module)``
    discovery. Excluded from the static-prompt family rollup on purpose —
    they already have their own dedicated top-level prompt section.
    """
    node = snapshot.module_nodes.get(module)
    if node is None:
        return []
    member_names = set(node.member_top_level_tool_names) - already_covered
    if not member_names:
        return []
    top_level_by_name = {
        spec.name: spec for spec in snapshot.tool_specs if not spec.module
    }
    return sorted(
        (spec for name, spec in top_level_by_name.items() if name in member_names),
        key=lambda spec: spec.name,
    )


@dataclass(frozen=True, slots=True)
class ModuleInfoMember:
    """One tool or Handle method in a module's structured ``man()`` catalog."""

    name: str
    signature: str
    summary: str


@dataclass(frozen=True, slots=True)
class ModuleInfoHandle:
    """One reachable Handle type in a module's structured ``man()`` catalog."""

    name: str
    summary: str
    methods: tuple[ModuleInfoMember, ...]
    attributes: tuple[HandleAttributeSpec, ...] = ()


def module_info_catalog(
    snapshot: ToolDocsSnapshot,
    module: str,
) -> tuple[tuple[ModuleInfoMember, ...], tuple[ModuleInfoHandle, ...]]:
    """Every owned tool and every reachable Handle method for ``man(module)``.

    Each member is one call line (Shape returns inlined) plus the whole
    description, including the universal ``state`` method.
    """
    tools = _module_tool_specs(snapshot, module)
    extra = _member_top_level_tool_specs(
        snapshot, module, frozenset(t.name for t in tools)
    )
    tool_members = tuple(
        ModuleInfoMember(
            name=spec.name,
            signature=signature_with_inline_shapes(spec.signature, snapshot.shape_docs),
            summary=_agent_description(spec.description),
        )
        for spec in (*tools, *extra)
    )
    owners = _handle_modules(snapshot)
    root_handle_types = _module_handle_roots(snapshot, module, owners)
    handle_members = tuple(
        ModuleInfoHandle(
            name=handle.handle_type,
            summary=_agent_description(handle.description),
            attributes=handle.attributes,
            methods=tuple(
                ModuleInfoMember(
                    name=method.name,
                    signature=signature_with_inline_shapes(
                        method.signature, snapshot.shape_docs
                    ),
                    summary=_agent_description(method.description),
                )
                for method in handle.methods
            ),
        )
        for handle in _reachable_handle_specs(snapshot, root_handle_types)
    )
    return tool_members, handle_members


def render_module_catalog(
    snapshot: ToolDocsSnapshot,
    module: str,
) -> list[str]:
    """Render one module's info catalog as compact signature-plus-summary lines.

    An overview module names reachable Handle types and points ``man`` at
    them; it does not dump every method signature.
    """
    tools, handles = module_info_catalog(snapshot, module)
    lines: list[str] = []
    for spec in tools:
        lines.append(spec.signature)
        for line in spec.summary.splitlines():
            lines.append(f"  {line}")
    for handle in handles:
        lines.append(f"class {handle.name}")
        for line in handle.summary.splitlines():
            lines.append(f"  {line}")
        lines.extend(
            f"  {line}"
            for line in handle_state_definition_lines(snapshot.shape_docs, handle.name)
        )
        for attribute in handle.attributes:
            lines.append(f"  {attribute.signature}")
        if handle.methods:
            lines.append("")
            lines.append("Handle methods:")
            for method in handle.methods:
                lines.append(f"  {method.signature}")
                for line in method.summary.splitlines():
                    lines.append(f"    {line}")
    return lines


__all__ = [
    "ModuleInfoHandle",
    "ModuleInfoMember",
    "first_paragraph",
    "handle_state_definition_lines",
    "included_module_names",
    "module_info_catalog",
    "project_callable_capabilities",
    "reachable_handle_specs",
    "receiver_module_snapshot",
    "render_capability_catalog",
    "render_module_catalog",
    "resident_callable_names",
    "signature_with_inline_shapes",
    "static_catalog_named_handle_methods",
]
