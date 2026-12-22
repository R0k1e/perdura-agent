"""Single source of truth for agent-facing documentation rendering."""

from __future__ import annotations

import inspect
import types as py_types
from collections.abc import Callable, Mapping
from typing import TypeGuard

from perdura.abi.execution.scope_write import scope_write_table
from perdura.abi.notice.agent_context import AgentCapabilityMemberKind
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.notice.message_transform import MAILBOX_META_SHAPE
from perdura.abi.tool.catalog import (
    ABSENT_MODULE_STATE,
    absent_module_statement,
    absent_name_statement,
    first_paragraph,
    handle_state_definition_lines,
    included_module_names,
    module_info_catalog,
    project_callable_capabilities,
    receiver_module_snapshot,
    render_capability_catalog,
    render_module_catalog,
)
from perdura.abi.tool.documentation_snapshot import ModuleNodeSnapshot, ToolDocsSnapshot
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.info_doc import InfoDoc, InfoHandle, InfoMember
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.shape_documentation import (
    ShapeDoc,
    inline_shape_text,
    shape_definition_lines,
    signature_with_inline_shapes,
)
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CancellableProtocol,
    HandleSpec,
    HistoricalProtocol,
    InteractionEndpointProtocol,
    MessageEndpointProtocol,
    ObservableProtocol,
    ReplyAnchorProtocol,
    SessionProtocol,
    ToolGist,
    ToolSpec,
)
from perdura.plugins.builtin.browser.info_disclosure import HANDLE_INFO_ENTRY_METHODS
from perdura.primitive.text import clip_cell

MAN_SUMMARY_LINE_CHARS = 100
MAN_MEMBER_SUMMARY_CHARS = 70
MAN_MODULE_TOOL_SUMMARY_CHARS = 140

# The keys of a mailbox item's meta, written once for every concept text that names it.
_MAILBOX_META_TEXT = inline_shape_text(MAILBOX_META_SHAPE)

UNDOCUMENTED_INFO_KIND = "unknown"
"""The ``InfoDoc.kind`` of a name this documentation snapshot does not document.

The one place the distinction is spelled: a caller asks whether a name is
documented by comparing against this, rather than repeating the literal.
"""


def _handle_info_entry_names(handle_name: str) -> frozenset[str] | None:
    """ENTRY method names for a Handle whose info page is split, else None."""

    return HANDLE_INFO_ENTRY_METHODS.get(handle_name)


def _info_text(
    *,
    kind: str,
    text: str,
    target: str | None = None,
    summary: str = "",
    tools: tuple[InfoMember, ...] = (),
    handles: tuple[InfoHandle, ...] = (),
    related: tuple[str, ...] = (),
) -> InfoDoc:
    return InfoDoc(
        kind=kind,
        text=text,
        target=target,
        summary=summary,
        tools=tools,
        handles=handles,
        related=related,
    )


def _format_module_info_text(
    module_name: str,
    info_doc: str,
    related_pairs: list[tuple[str, ModuleDocs]],
    catalog_lines: list[str],
) -> str:
    lines = [f"Module '{module_name}'"]
    if info_doc:
        lines.extend(
            f"  {line}" if index == 0 else line
            for index, line in enumerate(info_doc.splitlines())
        )
    if catalog_lines:
        lines.append("")
        lines.append("Signatures:")
        lines.extend(f"  {line}" for line in catalog_lines)
    if related_pairs:
        lines.append("")
        lines.append("Related modules:")
        for child_name, child_docs in related_pairs:
            lines.append(f"  await man('{child_name}')")
            prompt_summary = child_docs.prompt_summary.strip()
            if prompt_summary:
                lines.append(f"    {prompt_summary}")
    return "\n".join(lines)


def _is_module_like(obj: object) -> TypeGuard[object]:
    return bool(getattr(obj, "_is_module", False))


def _public_methods(obj: object) -> list[tuple[str, Callable[..., object]]]:
    methods: list[tuple[str, Callable[..., object]]] = []
    for method_name in sorted(dir(obj)):
        if method_name.startswith("_"):
            continue
        value = getattr(obj, method_name, None)
        if value is None or not callable(value):
            continue
        methods.append((method_name, value))
    return methods


def _signature_for_callable(
    name: str,
    obj: Callable[..., object],
    shape_docs: Mapping[str, ShapeDoc],
) -> str:
    explicit_signature = getattr(obj, "_tool_signature", None)
    if isinstance(explicit_signature, str) and explicit_signature:
        return signature_with_inline_shapes(explicit_signature, shape_docs)
    # Agent-facing docs and prompt surfaces must not invent placeholder
    # examples such as `foo(param=value)`.
    try:
        return f"{name}{inspect.signature(obj)!s}"
    except (ValueError, TypeError):
        return name


def _first_line(text: str, *, limit: int = MAN_SUMMARY_LINE_CHARS) -> str:
    line = text.strip().split("\n", 1)[0].strip()
    return clip_cell(line, limit) if line else ""


def _tool_specs_for_module(
    tool_docs_snapshot: ToolDocsSnapshot | None,
    module_name: str,
) -> list[ToolSpec]:
    if tool_docs_snapshot is None:
        return []
    return sorted(
        (spec for spec in tool_docs_snapshot.tool_specs if spec.module == module_name),
        key=lambda spec: spec.name,
    )


def _top_level_tool_specs(
    tool_docs_snapshot: ToolDocsSnapshot | None,
) -> list[ToolSpec]:
    if tool_docs_snapshot is None:
        return []
    return sorted(
        (spec for spec in tool_docs_snapshot.tool_specs if spec.module == ""),
        key=lambda spec: spec.name,
    )


def _handle_spec_from_class(handle_class: type[object]) -> HandleSpec | None:
    handle_contract = getattr(handle_class, "contract", None)
    if not isinstance(handle_contract, HandleSpec):
        return None
    return handle_contract


def _handle_spec_by_name(
    tool_docs_snapshot: ToolDocsSnapshot | None,
    handle_name: str,
) -> HandleSpec | None:
    if tool_docs_snapshot is None:
        return None
    for spec in tool_docs_snapshot.handle_specs:
        if spec.handle_type == handle_name:
            return spec
    return None


def _child_module_docs(
    tool_docs_snapshot: ToolDocsSnapshot | None,
    module_name: str,
) -> list[tuple[str, ModuleDocs]]:
    if tool_docs_snapshot is None:
        return []
    node = tool_docs_snapshot.module_nodes.get(module_name)
    if node is None:
        return []
    shown = included_module_names(tool_docs_snapshot)
    children: list[tuple[str, ModuleDocs]] = []
    for child_name, child_node in sorted(
        tool_docs_snapshot.module_nodes.items(), key=lambda item: item[0]
    ):
        if child_node.parent_full_name != module_name or child_name not in shown:
            continue
        child_docs = tool_docs_snapshot.module_docs.get(child_name)
        if child_docs is not None:
            children.append((child_name, child_docs))
    return children


def _resolve_module_node(
    tool_docs_snapshot: ToolDocsSnapshot | None,
    module_name: str,
) -> ModuleNodeSnapshot | None:
    if tool_docs_snapshot is None:
        return None
    return tool_docs_snapshot.module_nodes.get(module_name)


def _resolve_module_and_remainder(
    tool_docs_snapshot: ToolDocsSnapshot | None,
    name: str,
) -> tuple[ModuleNodeSnapshot, tuple[str, ...]] | None:
    if tool_docs_snapshot is None:
        return None
    segments = tuple(segment for segment in name.split(".") if segment)
    if not segments:
        return None
    current_name = segments[0]
    root_names = {
        node.full_name
        for node in tool_docs_snapshot.module_nodes.values()
        if not node.parent_full_name
    }
    if current_name not in root_names:
        return None
    current_node = tool_docs_snapshot.module_nodes.get(current_name)
    if current_node is None:
        return None
    index = 1
    while index < len(segments):
        next_name = f"{current_name}.{segments[index]}"
        next_node = tool_docs_snapshot.module_nodes.get(next_name)
        if next_node is None or next_node.parent_full_name != current_name:
            break
        current_name = next_name
        current_node = next_node
        index += 1
    return (current_node, segments[index:])


def _render_shape_doc(shape: ShapeDoc) -> list[str]:
    lines = list(shape_definition_lines(shape))
    summary = shape.summary.strip()
    if summary:
        lines.append(f"  {summary}")
    for field in shape.fields:
        required_marker = "required" if field.required else "optional"
        lines.append(f"  {field.name}: {field.type_text} ({required_marker})")
        lines.append(f"    {field.description}")
    return lines


def _render_callable(
    obj: Callable[..., object], shape_docs: Mapping[str, ShapeDoc]
) -> str:
    name = getattr(obj, "__name__", repr(obj))
    name_text = name if isinstance(name, str) else repr(obj)
    lines = [_signature_for_callable(name_text, obj, shape_docs)]
    doc = getattr(obj, "_tool_full_doc", None)
    full_doc = doc if isinstance(doc, str) else inspect.getdoc(obj) or ""
    if full_doc:
        lines.extend(f"  {line}" for line in full_doc.splitlines())
    return "\n".join(lines)


def _render_class(cls: type, shape_docs: Mapping[str, ShapeDoc]) -> str:
    lines = [f"class {cls.__name__}"]
    if cls.__doc__:
        first = _first_line(cls.__doc__)
        if first:
            lines.append(f"  {first}")
    methods = _public_methods(cls)
    if methods:
        lines.append("")
        lines.append("Methods:")
        for method_name, value in methods:
            lines.append(f"  {_signature_for_callable(method_name, value, shape_docs)}")
            doc = inspect.getdoc(value) or ""
            first = _first_line(doc, limit=MAN_MEMBER_SUMMARY_CHARS) if doc else ""
            if first:
                lines.append(f"    {first}")
    return "\n".join(lines)


def _render_instance(obj: object, shape_docs: Mapping[str, ShapeDoc]) -> str:
    cls = type(obj)
    lines = [f"<{cls.__qualname__}>"]
    if cls.__doc__:
        first = _first_line(cls.__doc__)
        if first:
            lines.append(f"  {first}")
    methods = _public_methods(obj)
    lines.append("")
    lines.append("Methods:")
    if not methods:
        lines.append("  (no public methods)")
        return "\n".join(lines)
    for method_name, value in methods:
        lines.append(f"  {_signature_for_callable(method_name, value, shape_docs)}")
        doc = inspect.getdoc(value) or ""
        first = _first_line(doc, limit=MAN_MEMBER_SUMMARY_CHARS) if doc else ""
        if first:
            lines.append(f"    {first}")
    return "\n".join(lines)


def _render_handle_class(cls: type[object], shape_docs: Mapping[str, ShapeDoc]) -> str:
    spec = _handle_spec_from_class(cls)
    return _render_handle_spec(
        spec, handle_name=cls.__name__, doc=cls.__doc__, shape_docs=shape_docs
    )


def _render_handle_spec(
    spec: HandleSpec | None,
    *,
    handle_name: str,
    doc: str | None = None,
    shape_docs: Mapping[str, ShapeDoc],
) -> str:
    lines = [f"class {handle_name}"]
    summary = (spec.description if spec is not None else (doc or "")).strip()
    if summary:
        lines.append(f"  {summary}")
    lines.extend(
        f"  {line}" for line in handle_state_definition_lines(shape_docs, handle_name)
    )
    if spec is not None:
        for attribute in spec.attributes:
            lines.append(f"  {attribute.signature}")
            lines.extend(f"    {line}" for line in attribute.description.splitlines())
        methods = spec.methods
        entry_names = _handle_info_entry_names(handle_name)
        if methods:
            lines.append("")
            lines.append("Handle methods:")
            interior: list[str] = []
            for method in methods:
                if entry_names is not None and method.name not in entry_names:
                    interior.append(method.name)
                    continue
                lines.append(
                    f"  {signature_with_inline_shapes(method.signature, shape_docs)}"
                )
                lines.extend(f"    {line}" for line in method.description.splitlines())
            if interior:
                lines.append("")
                lines.append("Also:")
                for name in interior:
                    lines.append(f"  {name} — await man('{handle_name}.{name}')")
    return "\n".join(lines)


def _render_python_module(
    module: py_types.ModuleType, shape_docs: Mapping[str, ShapeDoc]
) -> str:
    version = getattr(module, "__version__", None)
    header = f"module '{module.__name__}'"
    if version:
        header += f" ({version})"
    lines = [header]
    if module.__doc__:
        first = _first_line(module.__doc__)
        if first:
            lines.append(f"  {first}")
    classes: list[tuple[str, type]] = []
    functions: list[tuple[str, Callable[..., object]]] = []
    for attr_name in sorted(dir(module)):
        if attr_name.startswith("_"):
            continue
        value = getattr(module, attr_name, None)
        if value is None:
            continue
        if isinstance(value, type):
            classes.append((attr_name, value))
            continue
        if callable(value):
            functions.append((attr_name, value))
    if classes:
        lines.append("")
        lines.append("Classes:")
        for class_name, cls in classes:
            try:
                signature = str(inspect.signature(cls))
            except (ValueError, TypeError):
                signature = ""
            lines.append(f"  {class_name}{signature}")
            doc = inspect.getdoc(cls) or ""
            first = _first_line(doc, limit=MAN_MEMBER_SUMMARY_CHARS) if doc else ""
            if first:
                lines.append(f"    {first}")
    if functions:
        lines.append("")
        lines.append("Functions:")
        for function_name, function in functions:
            lines.append(
                f"  {_signature_for_callable(function_name, function, shape_docs)}"
            )
            doc = inspect.getdoc(function) or ""
            first = _first_line(doc, limit=MAN_MEMBER_SUMMARY_CHARS) if doc else ""
            if first:
                lines.append(f"    {first}")
    return "\n".join(lines)


def _is_base_handle_instance(obj: object) -> bool:
    return isinstance(obj, BaseHandle)


class ToolDocProvider:
    """Render the agent-facing docs surface from canonical tool contracts.

    Ownership rules:

    - static prompt is first-hop only
    - guide is runtime next-hop only
    - ``man()`` is the low-frequency fallback reference

    Public-signature rules:

    - render explicit async/sync markers
    - render explicit argument and return types
    - keep the first-call shape directly callable from one read
    - expand local helper fragments such as ``InputField`` inline when the
      agent would otherwise need a second lookup just to build the payload
    - keep ``man()`` as fallback detail, not as the place where the first
      callable payload shape is explained for the first time

    Rendering rules:

    - the static prompt may expose only first-hop summaries and entrypoints
    - runtime guide text must stay outside module docs and outside this
      renderer's prompt path
    - ``man()`` may add fallback shape detail, but it must render the same
      canonical signatures the prompt surface already exposes
    """

    def __init__(self, tool_docs_snapshot: ToolDocsSnapshot | None = None) -> None:
        self._tool_docs_snapshot = (
            None
            if tool_docs_snapshot is None
            else receiver_module_snapshot(tool_docs_snapshot)
        )

    def render(self, target: object | str | None = None) -> InfoDoc:
        if target is None:
            return self._render_index()
        if isinstance(target, str):
            return self._render_named(target)
        return _info_text(
            kind="object",
            text=self._render_object(target),
            target=type(target).__name__,
        )

    def _render_index(self) -> InfoDoc:
        lines = ["await man(target) -> InfoDoc"]
        lines.append("")
        lines.append(
            "Use await man() with a module, tool, handle, Python object, or concept name."
        )
        lines.append(
            "Concepts: mailbox, fact, me. Handle protocols: AsyncResult, Cancellable, Observable, Historical, MessageEndpoint, InteractionEndpoint, ReplyAnchor, Session."
        )
        lines.append("")
        tools: list[InfoMember] = []
        handles: list[InfoHandle] = []
        modules: list[str] = []
        if self._tool_docs_snapshot is not None:
            capabilities = project_callable_capabilities(self._tool_docs_snapshot)
            for capability in capabilities:
                if capability.kind == "module":
                    modules.append(capability.name)
                if capability.kind == "primitive" and capability.signature:
                    tools.append(
                        InfoMember(name=capability.name, signature=capability.signature)
                    )
                if capability.kind == "handle":
                    handles.append(
                        InfoHandle(
                            name=capability.name,
                            methods=tuple(
                                InfoMember(name=m.name, signature=m.signature)
                                for m in capability.members
                                if m.kind is AgentCapabilityMemberKind.METHOD
                                and m.signature
                            ),
                        )
                    )
                for member in capability.members:
                    if (
                        capability.kind == "module"
                        and member.kind is AgentCapabilityMemberKind.TOOL
                        and member.signature
                    ):
                        tools.append(
                            InfoMember(
                                name=f"{capability.name}.{member.name}",
                                signature=member.signature,
                            )
                        )
                    if member.kind is AgentCapabilityMemberKind.HANDLE:
                        handles.append(
                            InfoHandle(
                                name=member.name,
                                methods=tuple(
                                    InfoMember(name=m.name, signature=m.signature)
                                    for m in member.members
                                    if m.kind is AgentCapabilityMemberKind.METHOD
                                    and m.signature
                                ),
                            )
                        )
            lines.extend(render_capability_catalog(capabilities))
        return _info_text(
            kind="index",
            text="\n".join(lines),
            tools=tuple(tools),
            handles=tuple(handles),
            related=tuple(modules),
        )

    def _render_named(self, name: str) -> InfoDoc:
        normalized = self._normalize_named_lookup(name)
        if normalized in {
            "mailbox",
            "fact",
            "me",
        }:
            return _info_text(
                kind="concept",
                text=self._render_concept(normalized),
                target=normalized,
            )
        if normalized.startswith("fact."):
            fact_schema = self._render_fact_schema_by_name(normalized)
            if fact_schema is not None:
                return _info_text(kind="concept", text=fact_schema, target=normalized)
        protocol_docs = self._render_protocol_by_name(normalized)
        if protocol_docs is not None:
            return _info_text(kind="protocol", text=protocol_docs, target=normalized)
        module_docs = self._render_module_by_name(normalized)
        if module_docs is not None:
            return module_docs
        if "." in normalized:
            for spec in (
                self._tool_docs_snapshot.handle_specs
                if self._tool_docs_snapshot is not None
                else ()
            ):
                for attribute in spec.attributes:
                    if normalized in {
                        f"{spec.handle_type}.{attribute.name}",
                        f"{spec.visible_prefix}.{spec.handle_type}.{attribute.name}",
                    }:
                        return _info_text(
                            kind="handle_attribute",
                            target=normalized,
                            text=f"{attribute.signature}\n  {attribute.description}",
                            handles=(
                                InfoHandle(
                                    name=spec.handle_type, attributes=(attribute,)
                                ),
                            ),
                        )
            handle_name, separator, method_name = normalized.partition(".")
            if separator:
                direct_handle_method_docs = self._render_handle_method_by_name(
                    handle_name,
                    method_name,
                )
                if direct_handle_method_docs is not None:
                    return _info_text(
                        kind="handle_method",
                        text=direct_handle_method_docs,
                        target=normalized,
                    )
            qualified_handle_docs = self._render_qualified_handle_method_by_name(
                normalized
            )
            if qualified_handle_docs is not None:
                return _info_text(
                    kind="handle_method",
                    text=qualified_handle_docs,
                    target=normalized,
                )
            tool_docs = self._render_tool_by_qualified_name(normalized)
            if tool_docs is not None:
                return tool_docs
            handle_docs = self._render_handle_method_by_qualified_name(normalized)
            if handle_docs is not None:
                return _info_text(
                    kind="handle_method", text=handle_docs, target=normalized
                )
            handle_name, method_name = normalized.split(".", 1)
            handle_docs = self._render_handle_method_by_name(handle_name, method_name)
            if handle_docs is not None:
                return _info_text(
                    kind="handle_method", text=handle_docs, target=normalized
                )
        top_level_docs = self._render_top_level_tool_by_name(normalized)
        if top_level_docs is not None:
            return top_level_docs
        handle_docs = self._render_handle_by_name(normalized)
        if handle_docs is not None:
            return handle_docs
        shape_docs = self._render_shape_by_name(normalized)
        if shape_docs is not None:
            return _info_text(kind="shape", text=shape_docs, target=normalized)
        item_docs = self._render_item_by_name(normalized)
        if item_docs is not None:
            return _info_text(kind="item", text=item_docs, target=normalized)
        absent = (
            self._tool_docs_snapshot.absent_modules.get(normalized)
            if self._tool_docs_snapshot is not None
            else None
        )
        if absent is not None:
            return _info_text(
                kind="module",
                target=normalized,
                summary=absent_module_statement(absent),
                text=f"module {normalized} ({ABSENT_MODULE_STATE}): "
                + absent_module_statement(absent),
            )
        missing = self._absent_name_statement(normalized)
        if missing is not None:
            return _info_text(
                kind="tool", target=normalized, summary=missing, text=missing
            )
        return _info_text(
            kind=UNDOCUMENTED_INFO_KIND,
            target=normalized,
            text=(
                f"Unknown documentation target: {normalized!r}. Named lookup requires "
                "an exact registered target; it does not search natural-language topics. "
                "Use await man() for the documentation index or await skill.list() for task-matching "
                "Skill discovery."
            ),
        )

    def _normalize_named_lookup(self, name: str) -> str:
        normalized = name.strip()
        if normalized in {"packages", "me.packages"}:
            if self._module_docs("packages") is not None:
                return "packages"
            return "PackagesHandle"
        return normalized

    def _render_object(self, obj: object) -> str:
        if _is_module_like(obj):
            short_name = getattr(obj, "_short_name", None)
            if isinstance(short_name, str) and short_name:
                return self._render_module_like(obj)
        if isinstance(obj, py_types.ModuleType):
            return _render_python_module(obj, self._shape_docs())
        if _is_base_handle_instance(obj):
            return _render_handle_class(type(obj), self._shape_docs())
        if isinstance(obj, type):
            if issubclass(obj, BaseHandle):
                return _render_handle_class(obj, self._shape_docs())
            return _render_class(obj, self._shape_docs())
        if callable(obj):
            return _render_callable(obj, self._shape_docs())
        return _render_instance(obj, self._shape_docs())

    def _render_concept(self, name: str) -> str:
        fact_schema = self._render_fact_schema_by_name(name)
        if fact_schema is not None:
            return fact_schema
        if name == "mailbox":
            persistence = (
                "Bind an item in the Step it arrived to use it in later Steps."
                if "runtime.namespace" not in self._withdrawn_modules()
                else "Names do not survive the Step; use the item now, or save needed values in files."
            )
            work_refs = (
                "\n  work.create(refs=[item]) may cite a message or record."
                if "work" not in self._withdrawn_modules()
                else ""
            )
            return (
                "mailbox\n"
                "  me.mailbox[step] is a tuple; iterate or take len() of that tuple, not me.mailbox.\n"
                "  [Mailbox] Step=N shows me.mailbox[N][i], with zero-based indices. An absolute coordinate such as me.mailbox[7][2] always names the same item; me.mailbox[me.step][i] changes because me.step advances.\n"
                f"  {persistence}\n"
                "  Read item.gist for content and item.meta for routing and time; do not parse the rendered display or read item.data.\n"
                f"  item.meta -> {_MAILBOX_META_TEXT}\n"
                "  item.meta['at'] is an ISO-8601 string; item.meta['authority'] has the meanings in [Model]. item.guide explains this item; item.memory holds recall hits. Tool rows also expose tool and error.\n"
                "  A communication item has reply(...), messages(...) and thread. Use item.reply(...) for that conversation and a destination Handle for a new conversation; records have no reply."
                f"{work_refs}"
            )
        if name == "fact":
            return (
                "fact\n"
                "  A fact is what one Mailbox item states: item.meta['name'] gives its type, item.gist its content. For meta fields see await man('mailbox')."
            )
        if name == "me":
            return (
                "me\n"
                "  me is the read-only current-Step binding. [Me] describes the fields available here.\n"
                "  me.context is your own AgentHandle; its instructions are also me.instructions.\n"
                "  me.mailbox: see await man('mailbox'). me.packages: see await man('packages').\n"
                "  me.detached_handles maps the original path of a Handle whose container was lost to the recovered Handle.\n"
                "  A ChannelHandle represents one conversation. Use the selected message's Handle to reply to it; use send() on a channel Handle for a new message.\n"
                "  Human requests need a ChannelHandle with person_present: a person's message, me.dashboard or an available IM session."
            )
        raise ValueError(f"Unknown concept: {name}")

    def _render_protocol_by_name(self, name: str) -> str | None:
        protocols = {
            "AsyncResult": AsyncResultProtocol(
                gist=ToolGist.VALUE, result_authority=MessageAuthority.RUNTIME
            ),
            "Cancellable": CancellableProtocol(operation="operation.cancel"),
            "Observable": ObservableProtocol(
                operation="operation.observe", gist=ToolGist.VALUE
            ),
            "Historical": HistoricalProtocol(
                operation="operation.history", gist=ToolGist.VALUE
            ),
            "MessageEndpoint": MessageEndpointProtocol(
                send_operation="endpoint.send",
                messages_operation="endpoint.messages",
            ),
            "InteractionEndpoint": InteractionEndpointProtocol(),
            "Session": SessionProtocol(close_operation="session.close"),
            "ReplyAnchor": ReplyAnchorProtocol(),
        }
        protocol = protocols.get(name)
        if protocol is None:
            return None
        lines = [f"Handle Protocol '{name}'"]
        if name == "AsyncResult":
            lines.append(
                "  await handle waits for the terminal result and returns it or raises "
                "the typed operation failure. Cancelling the wait, or an "
                "asyncio.timeout around it, leaves the operation running."
            )
        for method in protocol.methods():
            lines.append(
                f"  {signature_with_inline_shapes(method.signature, self._shape_docs())}"
            )
            lines.extend(f"    {line}" for line in method.description.splitlines())
        return "\n".join(lines)

    def _render_fact_schema_by_name(self, name: str) -> str | None:
        schemas = {
            "fact.step.failed": (
                "step.failed",
                "Sandbox step execution failed.",
                (
                    "executed_through",
                    "failure_site",
                    "failure_code",
                    "exception",
                    "completed_tool_calls",
                    "tail_failure",
                    "access_denial",
                ),
            ),
            "fact.tool.result": (
                "tool.result",
                "Mailbox receipt for one visible tool invocation. It is not the current step's Python return value and does not replace canonical domain Messages.",
                (
                    "tool_name",
                    "tool_call_id",
                    "ok",
                    "duration_ms",
                    "return_type",
                    "result_emission",
                    "result_value_excerpt",
                    "effect_committed",
                    "error",
                    "error_type",
                    "work_item_id",
                ),
            ),
            "fact.user.message": (
                "user.message",
                "User-authored message routed to an agent inbox.",
                ("text", "sender", "resume_eligible"),
            ),
        }
        schema = schemas.get(name)
        if schema is None:
            return None
        fact_name, purpose, fields = schema
        return (
            f"{fact_name}\n"
            f"  {purpose}\n"
            f"  Payload fields: {', '.join(fields)}.\n"
            "  Read the item gist directly; see await man('mailbox') for its public fields."
        )

    def _render_module_by_name(self, module_name: str) -> InfoDoc | None:
        module_node = _resolve_module_node(self._tool_docs_snapshot, module_name)
        if module_node is None:
            return None
        module_docs = self._module_docs(module_name)
        if module_docs is None:
            return None
        info_doc = module_docs.info_doc.strip()

        tools: tuple[InfoMember, ...] = ()
        handles: tuple[InfoHandle, ...] = ()
        if self._tool_docs_snapshot is not None:
            catalog_tools, catalog_handles = module_info_catalog(
                self._tool_docs_snapshot, module_name
            )
            tools = tuple(
                InfoMember(
                    name=item.name, signature=item.signature, summary=item.summary
                )
                for item in catalog_tools
            )
            handles = tuple(
                InfoHandle(
                    name=item.name,
                    summary=item.summary,
                    attributes=item.attributes,
                    methods=tuple(
                        InfoMember(
                            name=method.name,
                            signature=method.signature,
                            summary=method.summary,
                        )
                        for method in item.methods
                    ),
                )
                for item in catalog_handles
            )
        child_modules = _child_module_docs(self._tool_docs_snapshot, module_name)
        related = tuple(child_name for child_name, _ in child_modules)
        catalog_lines = (
            render_module_catalog(self._tool_docs_snapshot, module_name)
            if self._tool_docs_snapshot is not None
            else []
        )
        text = _format_module_info_text(
            module_name,
            "\n".join(
                part
                for part in (info_doc, self._scope_write_table(module_name))
                if part
            ),
            child_modules,
            catalog_lines,
        )
        return InfoDoc(
            target=module_name,
            kind="module",
            summary=(
                first_paragraph(info_doc) if info_doc else module_docs.prompt_summary
            ),
            tools=tools,
            handles=handles,
            related=related,
            text=text,
        )

    def _render_module_like(self, module: object) -> str:
        module_name = getattr(module, "_short_name", "")
        tool_names = getattr(module, "_tool_names", [])
        descriptions = getattr(module, "_tool_descriptions", {})
        header = f"Module '{module_name}'"
        lines = [header]
        if not isinstance(tool_names, list):
            return header
        for tool_name in tool_names:
            lines.append(f"  {tool_name}")
            description = (
                descriptions.get(tool_name) if isinstance(descriptions, dict) else None
            )
            if isinstance(description, str) and description:
                lines.append(
                    f"    {_first_line(description, limit=MAN_MODULE_TOOL_SUMMARY_CHARS)}"
                )
        return "\n".join(lines)

    def _shape_docs(self) -> Mapping[str, ShapeDoc]:
        if self._tool_docs_snapshot is None:
            return {}
        return self._tool_docs_snapshot.shape_docs

    def _render_tool_by_name(self, module_name: str, tool_name: str) -> InfoDoc | None:
        for spec in _tool_specs_for_module(self._tool_docs_snapshot, module_name):
            if spec.name != tool_name:
                continue
            signature = signature_with_inline_shapes(spec.signature, self._shape_docs())
            summary = first_paragraph(spec.description)
            lines = [signature]
            if spec.description:
                lines.extend(f"  {line}" for line in spec.description.splitlines())
            return _info_text(
                kind="tool",
                target=spec.qualified_name,
                summary=summary,
                text="\n".join(lines),
                tools=(
                    InfoMember(name=spec.name, signature=signature, summary=summary),
                ),
            )
        if self._module_docs(module_name) is not None:
            for spec in _top_level_tool_specs(self._tool_docs_snapshot):
                if spec.name != tool_name:
                    continue
                signature = signature_with_inline_shapes(
                    spec.signature, self._shape_docs()
                )
                summary = first_paragraph(spec.description)
                lines = [f"{module_name}.{signature}"]
                if spec.description:
                    lines.extend(f"  {line}" for line in spec.description.splitlines())
                return _info_text(
                    kind="tool",
                    target=f"{module_name}.{spec.name}",
                    summary=summary,
                    text="\n".join(lines),
                    tools=(
                        InfoMember(
                            name=spec.name, signature=signature, summary=summary
                        ),
                    ),
                )
        return None

    def _render_tool_by_qualified_name(self, qualified_name: str) -> InfoDoc | None:
        resolved = _resolve_module_and_remainder(
            self._tool_docs_snapshot, qualified_name
        )
        if resolved is None:
            return None
        module_node, remainder = resolved
        if len(remainder) != 1:
            return None
        return self._render_tool_by_name(module_node.full_name, remainder[0])

    def _render_top_level_tool_by_name(self, tool_name: str) -> InfoDoc | None:
        for spec in _top_level_tool_specs(self._tool_docs_snapshot):
            if spec.name != tool_name:
                continue
            signature = signature_with_inline_shapes(spec.signature, self._shape_docs())
            summary = first_paragraph(spec.description)
            lines = [signature]
            if spec.description:
                lines.extend(f"  {line}" for line in spec.description.splitlines())
            return _info_text(
                kind="tool",
                target=spec.name,
                summary=summary,
                text="\n".join(lines),
                tools=(
                    InfoMember(name=spec.name, signature=signature, summary=summary),
                ),
            )
        return None

    def _render_handle_by_name(self, handle_name: str) -> InfoDoc | None:
        spec = _handle_spec_by_name(self._tool_docs_snapshot, handle_name)
        if spec is None:
            return None
        methods = tuple(
            InfoMember(
                name=method.name,
                signature=signature_with_inline_shapes(
                    method.signature, self._shape_docs()
                ),
                summary=first_paragraph(method.description),
            )
            for method in spec.methods
            if method.name != "state"
        )
        handle = InfoHandle(
            name=handle_name,
            summary=first_paragraph(spec.description),
            attributes=spec.attributes,
            methods=methods,
        )
        return _info_text(
            kind="handle",
            target=handle_name,
            summary=handle.summary,
            text=_render_handle_spec(
                spec, handle_name=handle_name, shape_docs=self._shape_docs()
            ),
            handles=(handle,),
        )

    def _render_item_by_name(self, name: str) -> str | None:
        """A Mailbox item kind an available module documents, by its meta name."""

        if self._tool_docs_snapshot is None:
            return None
        shown = included_module_names(self._tool_docs_snapshot)
        for module_name, docs in sorted(self._tool_docs_snapshot.module_docs.items()):
            if module_name not in shown:
                continue
            for item in docs.items:
                if item.name == name:
                    return (
                        f"{item.name}: a Mailbox item from module {module_name}\n"
                        + "\n".join(f"  {line}" for line in item.text.splitlines())
                    )
        return None

    def _render_shape_by_name(self, name: str) -> str | None:
        """CAP-012: ``man("ShapeName")`` resolves a Shape to its definition.

        The definition is the inline ``{"key": type, ...}`` text every other
        Agent-visible path prints, then the generated plain-dict sentence,
        followed by ``_render_shape_doc``'s complete per-field
        prose, for a Shape looked up by name whether or not a resident
        signature currently names it.
        """
        if self._tool_docs_snapshot is None:
            return None
        shape = self._tool_docs_snapshot.shape_docs.get(name)
        if shape is None:
            return None
        lines = _render_shape_doc(shape)
        return "\n".join(lines)

    def _render_handle_method_by_name(
        self,
        handle_name: str,
        method_name: str,
    ) -> str | None:
        spec = _handle_spec_by_name(self._tool_docs_snapshot, handle_name)
        if spec is None:
            return None
        for method in spec.methods:
            if method.name != method_name:
                continue
            signature = signature_with_inline_shapes(
                method.signature, self._shape_docs()
            )
            lines = [signature]
            if method.description:
                lines.extend(f"  {line}" for line in method.description.splitlines())
            return "\n".join(lines)
        return None

    def _render_qualified_handle_method_by_name(self, name: str) -> str | None:
        resolved = _resolve_module_and_remainder(self._tool_docs_snapshot, name)
        if resolved is None:
            return None
        _module_node, remainder = resolved
        if len(remainder) != 2:
            return None
        handle_name, method_name = remainder
        spec = _handle_spec_by_name(self._tool_docs_snapshot, handle_name)
        if spec is None:
            return None
        for method in spec.methods:
            if method.name != method_name:
                continue
            signature = signature_with_inline_shapes(
                method.signature, self._shape_docs()
            )
            lines = [signature]
            if method.description:
                lines.extend(f"  {line}" for line in method.description.splitlines())
            return "\n".join(lines)
        return None

    def _render_handle_method_by_qualified_name(self, name: str) -> str | None:
        resolved = _resolve_module_and_remainder(self._tool_docs_snapshot, name)
        if resolved is None:
            return None
        _module_node, remainder = resolved
        if len(remainder) != 2:
            return None
        handle_name, method_name = remainder
        return self._render_handle_method_by_name(handle_name, method_name)

    def _absent_name_statement(self, target: str) -> str | None:
        if self._tool_docs_snapshot is None:
            return None
        return next(
            (
                absent_name_statement(name, instead)
                for name, instead in self._tool_docs_snapshot.absent_names.items()
                if target == name or target.startswith(f"{name}.")
            ),
            None,
        )

    def _withdrawn_modules(self) -> frozenset[str]:
        if self._tool_docs_snapshot is None:
            return frozenset()
        return frozenset(self._tool_docs_snapshot.withdrawn_modules)

    def _scope_write_table(self, module_name: str) -> str:
        """Who writes each scoped call of this module and the modules beneath it."""

        if self._tool_docs_snapshot is None:
            return ""
        shown = included_module_names(self._tool_docs_snapshot)
        rows_by_operation = {
            row.operation.replace(
                "<provider>", name.removeprefix("comms.").removesuffix(".setup")
            ): row
            for name, docs in sorted(self._tool_docs_snapshot.module_docs.items())
            if name in shown
            and (name == module_name or name.startswith(f"{module_name}."))
            for row in docs.scope_writes
        }
        rows = tuple(
            row.model_copy(update={"operation": operation})
            for operation, row in rows_by_operation.items()
        )
        if not rows:
            return ""
        return "\n".join(
            (
                "A scoped call names its scope; who may name which is decided by "
                "the calling Agent's role:",
                scope_write_table(rows)
                .replace(
                    "the owning Context principal", "the Agent owning this Context"
                )
                .replace("the operator only", "the person only"),
            )
        )

    def _module_docs(self, module_name: str) -> ModuleDocs | None:
        if self._tool_docs_snapshot is None:
            return None
        if module_name not in included_module_names(self._tool_docs_snapshot):
            return None
        return self._tool_docs_snapshot.module_docs.get(module_name)


def render_info(
    target: object | str | None = None,
    *,
    tool_docs_snapshot: ToolDocsSnapshot | None = None,
) -> InfoDoc:
    """Render agent-facing documentation as a frozen structured object."""
    snapshot = (
        tool_docs_snapshot if isinstance(tool_docs_snapshot, ToolDocsSnapshot) else None
    )
    return ToolDocProvider(snapshot).render(target)


__all__ = [
    "UNDOCUMENTED_INFO_KIND",
    "InfoDoc",
    "InfoHandle",
    "InfoMember",
    "ToolDocProvider",
    "render_info",
]
