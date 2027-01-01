"""Every call shown in every built-in Skill and guide matches its real signature.

Parses Python code blocks and call examples from every built-in plugin's
SKILL.md, Skill reference files, module/tool/handle/shape docs, gateway
provider guides, and core execution protocols, then binds each call against
the live registered callable's real ``inspect.signature`` and checks that
``ASYNC_HANDLE`` calls are not awaited twice.
"""

from __future__ import annotations

import ast
import inspect
import re
from dataclasses import dataclass
from functools import cache

from helpers.builtin_plugins import register_standard_plugins
from perdura.abi.tool.specification import ToolReturnKind
from perdura.app.plugin_host.context import PluginContext
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.infra.plugin.package_archive import read_plugin_package_contents
from perdura.infra.runtime.builtin_plugin_packages import (
    canonical_builtin_plugin_packages,
)
from perdura.infra.runtime.registration import RuntimeDriverRegistry
from perdura.infra.runtime.sandbox.bootstrap_commands import resolve_sandbox_reference
from perdura.infra.runtime.sandbox.code_run_me import CodeRunMe
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.context.code_run_primitives import NeedsDecision
from perdura.kernel.execution.inference_prompt import (
    EXECUTION_PROTOCOL,
    MAINTENANCE_PROTOCOL,
)
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.plugins.tool.docs import ToolDocProvider

# Python builtins, stdlib helpers, and local example helpers that are not
# Perdura tool/handle calls.
_IGNORED_ROOTS = frozenset(
    {
        "asyncio",
        "dict",
        "float",
        "int",
        "json",
        "len",
        "list",
        "next",
        "on_message",
        "open",
        "Path",
        "perdura",
        "print",
        "quote",
        "report_to_user",
        "result",
        "set",
        "str",
    }
)

# Variable names used in built-in Skills and guides -> the Handle types they hold.
_RECEIVER_TYPES: dict[str, tuple[str, ...]] = {
    "account": ("EmailHandle",),
    "agent": ("AgentHandle",),
    "authoring_work": ("WorkItemHandle",),
    "child": ("AgentHandle",),
    "im_handle": ("ChannelHandle",),
    "item": ("WorkItemHandle",),
    "keyboard": ("KeyboardHandle",),
    "locator": ("LocatorHandle",),
    "mcp_server": ("MCPHandle",),
    "message": ("EmailMessageHandle", "CommunicationMessageHandle"),
    "mouse": ("MouseHandle",),
    "page": ("PageHandle",),
    "plugin_ui": ("LocatorHandle", "PageHandle"),
    "profile": ("IMConfiguredProfileHandle",),
    "session": ("BrowserSession", "IMSessionHandle", "ShellSessionHandle", "MCPHandle"),
    "setup": ("IMSetupHandle",),
    "setup_handle": ("IMSetupHandle",),
    "shell_invocation": ("ShellInvocationHandle",),
    "shell_session": ("ShellSessionHandle",),
    "sub": ("EventSubscriptionHandle",),
    "subscription": ("EventSubscriptionHandle",),
}

# Negative prose examples that explicitly name a call that does NOT exist or raises.
_NEGATIVE_PROSE_EXAMPLES = frozenset(
    {
        ("handle:PageHandle:desc", "click(selector)"),
    }
)

_FENCED_PYTHON = re.compile(r"```python\n(.*?)```", re.DOTALL)
_INLINE_CALL = re.compile(r"`([^`\n]+\([^`\n]*\))`")
_PROSE_CALL = re.compile(
    r"\b([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*"
    r"\((?:[^()\n]|\([^()\n]*\))*\))"
)
_PROSE_AWAITED_BIND = re.compile(
    r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*await\s+"
    r"([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*)\("
)


@dataclass(frozen=True)
class _CallableInfo:
    name: str
    signature: inspect.Signature
    submits_async_handle: bool


@dataclass(frozen=True)
class _SignatureIndex:
    tools: dict[str, _CallableInfo]
    handle_methods: dict[tuple[str, str], _CallableInfo]
    methods_by_name: dict[str, tuple[_CallableInfo, ...]]


def _python_signature(target: object) -> inspect.Signature:
    if isinstance(target, type):
        call = next(
            (
                cls.__dict__["__call__"]
                for cls in target.__mro__
                if cls is not object and "__call__" in cls.__dict__
            ),
            None,
        )
        sig = inspect.signature(call) if callable(call) else inspect.signature(target)
    elif callable(target):
        sig = inspect.signature(target)
    else:
        raise TypeError(f"Expected callable target, got {type(target).__name__}")
    params = list(sig.parameters.values())
    if params and params[0].name == "self":
        return sig.replace(parameters=params[1:])
    return sig


@cache
def _live_registry() -> PluginRegistry:
    registry = PluginRegistry()
    register_standard_plugins(
        PluginContext(
            plugin_name="builtin",
            egress=host_configured_egress,
            registry=registry,
            driver_registry=RuntimeDriverRegistry(VFSDispatcher(), browser_driver=None),
        )
    )
    return registry


@cache
def _signature_index() -> _SignatureIndex:
    registry = _live_registry()
    tools: dict[str, _CallableInfo] = {}
    for _owner, surface in registry.tool_surfaces():
        for decl in surface.tools:
            tool_cls = resolve_sandbox_reference(decl.package, decl.module, decl.cls)
            tools[decl.contract.qualified_name] = _CallableInfo(
                name=decl.contract.qualified_name,
                signature=_python_signature(tool_cls),
                submits_async_handle=(
                    decl.contract.return_kind is ToolReturnKind.ASYNC_HANDLE
                ),
            )

    for method_name in ("get", "history", "maintain", "capabilities"):
        member = getattr(CodeRunMe, method_name)
        tools[f"me.{method_name}"] = _CallableInfo(
            name=f"me.{method_name}",
            signature=_python_signature(member),
            submits_async_handle=False,
        )
    tools["NeedsDecision"] = _CallableInfo(
        name="NeedsDecision",
        signature=_python_signature(NeedsDecision),
        submits_async_handle=False,
    )

    handle_methods: dict[tuple[str, str], _CallableInfo] = {}
    by_name: dict[str, list[_CallableInfo]] = {}
    for handle_spec in registry.list_handle_specs():
        handle_cls = registry.handle_classes.resolve(handle_spec.handle_type)
        for method in handle_spec.methods:
            member = getattr(handle_cls, method.name)
            info = _CallableInfo(
                name=f"{handle_spec.handle_type}.{method.name}",
                signature=_python_signature(member),
                submits_async_handle=(
                    method.return_kind is ToolReturnKind.ASYNC_HANDLE
                ),
            )
            handle_methods[(handle_spec.handle_type, method.name)] = info
            by_name.setdefault(method.name, []).append(info)

    for (handle_type, method_name), info in tuple(handle_methods.items()):
        if handle_type == "ChannelHandle":
            tools[f"me.dashboard.{method_name}"] = info
        elif handle_type == "PackagesHandle":
            tools[f"me.packages.{method_name}"] = info

    return _SignatureIndex(
        tools=tools,
        handle_methods=handle_methods,
        methods_by_name={name: tuple(items) for name, items in by_name.items()},
    )


def _bind_call(
    signature: inspect.Signature,
    call: ast.Call,
    *,
    allow_empty_shorthand: bool,
) -> str | None:
    if allow_empty_shorthand and not call.args and not call.keywords:
        return None
    has_ellipsis = any(
        isinstance(arg, ast.Constant) and arg.value is Ellipsis for arg in call.args
    )
    has_starred = any(isinstance(arg, ast.Starred) for arg in call.args)
    positional = [
        object()
        for arg in call.args
        if not (isinstance(arg, ast.Constant) and arg.value is Ellipsis)
        and not isinstance(arg, ast.Starred)
    ]
    keywords: dict[str, object] = {}
    has_double_star = False
    for kw in call.keywords:
        if kw.arg is None:
            has_double_star = True
        else:
            keywords[kw.arg] = object()

    if has_ellipsis or has_starred or has_double_star:
        params = signature.parameters
        has_var_pos = any(
            p.kind is inspect.Parameter.VAR_POSITIONAL for p in params.values()
        )
        has_var_kw = any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
        )
        pos_params = [
            p
            for p in params.values()
            if p.kind
            in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if not has_var_pos and not has_starred and len(positional) > len(pos_params):
            return (
                f"too many positional arguments ({len(positional)} > "
                f"{len(pos_params)}) for {signature}"
            )
        if not has_var_kw:
            for key in keywords:
                if (
                    key not in params
                    or params[key].kind is inspect.Parameter.POSITIONAL_ONLY
                ):
                    return f"unexpected keyword argument {key!r} for {signature}"
        bound_pos = {param.name for param in pos_params[: len(positional)]}
        for key in keywords:
            if key in bound_pos:
                return f"multiple values for argument {key!r} in {signature}"
        return None

    try:
        signature.bind(*positional, **keywords)
    except TypeError as error:
        return f"{error} (real signature: {signature})"
    return None


def _dotted_parts(expr: ast.expr) -> list[str] | None:
    parts: list[str] = []
    current = expr
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
        parts.reverse()
        return parts
    if isinstance(expr, ast.Attribute):
        return ["<expr>", expr.attr]
    return None


def _resolve_candidates(
    index: _SignatureIndex, parts: list[str]
) -> tuple[_CallableInfo, ...]:
    dotted = ".".join(parts)
    if dotted == "setup.begin":
        return tuple(
            info for name, info in index.tools.items() if name.endswith(".setup.begin")
        )
    if dotted in index.tools:
        return (index.tools[dotted],)
    if dotted.startswith("dev.") and f"workspace.plugins.{dotted}" in index.tools:
        return (index.tools[f"workspace.plugins.{dotted}"],)
    if len(parts) == 2 and parts[0] in _RECEIVER_TYPES:
        return tuple(
            index.handle_methods[(handle_type, parts[1])]
            for handle_type in _RECEIVER_TYPES[parts[0]]
            if (handle_type, parts[1]) in index.handle_methods
        )
    if parts[0] == "<expr>" and len(parts) == 2:
        return index.methods_by_name.get(parts[1], ())
    if len(parts) == 2 and parts[1] in index.methods_by_name:
        return index.methods_by_name[parts[1]]
    if len(parts) == 1 and parts[0] in index.methods_by_name:
        return index.methods_by_name[parts[0]]
    return ()


def _check_call(
    index: _SignatureIndex,
    label: str,
    call: ast.Call,
    *,
    allow_empty_shorthand: bool,
    require_resolved: bool,
) -> list[str]:
    rendered = ast.unparse(call)
    if (label, rendered) in _NEGATIVE_PROSE_EXAMPLES:
        return []
    parts = _dotted_parts(call.func)
    if parts is None or parts[0] in _IGNORED_ROOTS:
        return []
    candidates = _resolve_candidates(index, parts)
    if not candidates:
        if require_resolved:
            return [f"[{label}] unresolved call: {rendered}"]
        return []
    errors = [
        f"{candidate.name}: {error}"
        for candidate in candidates
        if (
            error := _bind_call(
                candidate.signature,
                call,
                allow_empty_shorthand=allow_empty_shorthand,
            )
        )
        is not None
    ]
    if len(errors) == len(candidates):
        return [f"[{label}] {rendered} -> {'; '.join(errors)}"]
    return []


def _check_block_double_awaits(
    index: _SignatureIndex, label: str, tree: ast.Module
) -> list[str]:
    """Flag awaiting an ASYNC_HANDLE call into a variable and awaiting it again."""

    awaited_results: dict[str, str] = {}
    findings: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Await)
            and isinstance(node.value.value, ast.Call)
        ):
            parts = _dotted_parts(node.value.value.func)
            if parts is None or parts[0] in _IGNORED_ROOTS:
                continue
            candidates = _resolve_candidates(index, parts)
            if candidates and all(c.submits_async_handle for c in candidates):
                awaited_results[node.targets[0].id] = ast.unparse(node.value.value)
    for node in ast.walk(tree):
        if isinstance(node, ast.Await) and isinstance(node.value, ast.Name):
            source = awaited_results.get(node.value.id)
            if source is not None:
                findings.append(
                    f"[{label}] double await on ASYNC_HANDLE: {node.value.id!r} "
                    f"already awaited {source}; omit `await` when starting the "
                    "Handle or do not await the result a second time"
                )
    return findings


def _check_prose_double_awaits(
    index: _SignatureIndex, label: str, text: str
) -> list[str]:
    findings: list[str] = []
    for match in _PROSE_AWAITED_BIND.finditer(text):
        var_name, callee = match.group(1), match.group(2)
        parts = callee.split(".")
        candidates = _resolve_candidates(index, parts)
        if not (candidates and all(c.submits_async_handle for c in candidates)):
            continue
        remainder = text[match.end() :]
        if re.search(rf"\bawait\s+{re.escape(var_name)}\b", remainder):
            findings.append(
                f"[{label}] double await on ASYNC_HANDLE in prose: "
                f"`{var_name} = await {callee}(...)` followed by `await {var_name}`"
            )
    return findings


def _builtin_skill_documents() -> list[tuple[str, str]]:
    documents: list[tuple[str, str]] = []
    for package in canonical_builtin_plugin_packages():
        contents = read_plugin_package_contents(
            package.content, expected_digest=package.content_digest
        )
        for member_path, raw in sorted(contents.members.items()):
            if member_path.startswith("skills/") and member_path.endswith(".md"):
                documents.append(
                    (f"{package.manifest.name}:{member_path}", raw.decode("utf-8"))
                )
    return documents


def _builtin_guide_texts() -> list[tuple[str, str]]:
    registry = _live_registry()
    snapshot = registry.build_tool_docs_snapshot()
    provider = ToolDocProvider(snapshot)
    texts: list[tuple[str, str]] = [
        ("prompt:EXECUTION_PROTOCOL", EXECUTION_PROTOCOL),
        ("prompt:MAINTENANCE_PROTOCOL", MAINTENANCE_PROTOCOL),
    ]
    for concept in ("fact", "me", "NeedsDecision", "StaleSource"):
        texts.append((f"concept:{concept}", provider.render(concept).text))
    for module_name, docs in sorted(snapshot.module_docs.items()):
        if docs.prompt_summary:
            texts.append((f"module:{module_name}:summary", docs.prompt_summary))
        if docs.info_doc:
            texts.append((f"module:{module_name}:info", docs.info_doc))
        for item in docs.items:
            texts.append((f"item:{item.name}", item.text))
    for tool_spec in snapshot.tool_specs:
        if tool_spec.description:
            texts.append(
                (f"tool:{tool_spec.qualified_name}:desc", tool_spec.description)
            )
    for handle_spec in snapshot.handle_specs:
        if handle_spec.description:
            texts.append(
                (f"handle:{handle_spec.handle_type}:desc", handle_spec.description)
            )
        for method in handle_spec.methods:
            if method.description:
                texts.append(
                    (
                        f"handle:{handle_spec.handle_type}.{method.name}:desc",
                        method.description,
                    )
                )
    for shape_name, shape_doc in sorted(snapshot.shape_docs.items()):
        if shape_doc.summary:
            texts.append((f"shape:{shape_name}:summary", shape_doc.summary))
        for field in shape_doc.fields:
            if field.description:
                texts.append((f"shape:{shape_name}.{field.name}", field.description))
    for platform, gateway in sorted(registry.gateway_providers.items()):
        for attr in ("connect_description", "setup_hint", "post_connect_discovery"):
            value = getattr(gateway, attr, "")
            if value:
                texts.append((f"gateway:{platform}:{attr}", value))
        for action in gateway.agent_actions:
            texts.append((f"gateway:{platform}:agent_action", action))
    return texts


def test_every_call_in_every_builtin_skill_matches_its_real_signature() -> None:
    index = _signature_index()
    documents = _builtin_skill_documents()
    assert documents, "expected at least one built-in Skill document"

    findings: list[str] = []
    checked_calls = 0
    for doc_name, text in documents:
        for block_index, block in enumerate(_FENCED_PYTHON.findall(text)):
            label = f"{doc_name}:block{block_index}"
            tree = ast.parse(block)
            findings.extend(_check_block_double_awaits(index, label, tree))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    checked_calls += 1
                    findings.extend(
                        _check_call(
                            index,
                            label,
                            node,
                            allow_empty_shorthand=False,
                            require_resolved=True,
                        )
                    )
        for inline in _INLINE_CALL.findall(text):
            cleaned = inline.strip().removeprefix("await ")
            try:
                tree = ast.parse(cleaned, mode="eval")
            except SyntaxError:
                try:
                    tree = ast.parse(cleaned)
                except SyntaxError:
                    continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    checked_calls += 1
                    findings.extend(
                        _check_call(
                            index,
                            f"{doc_name}:inline",
                            node,
                            allow_empty_shorthand=True,
                            require_resolved=True,
                        )
                    )

    assert checked_calls > 0
    assert findings == [], "\n".join(findings)


def test_every_call_in_every_builtin_guide_matches_its_real_signature() -> None:
    index = _signature_index()
    guides = _builtin_guide_texts()
    assert guides

    findings: list[str] = []
    checked_calls = 0
    for label, text in guides:
        findings.extend(_check_prose_double_awaits(index, label, text))
        for match in _PROSE_CALL.finditer(text):
            expr = match.group(1)
            callee = expr.split("(", 1)[0]
            if (
                "." not in callee
                and callee not in index.tools
                and callee not in index.methods_by_name
            ):
                continue
            try:
                parsed = ast.parse(expr, mode="eval")
            except SyntaxError:
                continue
            if isinstance(parsed.body, ast.Call):
                checked_calls += 1
                findings.extend(
                    _check_call(
                        index,
                        label,
                        parsed.body,
                        allow_empty_shorthand=True,
                        require_resolved=False,
                    )
                )

    assert checked_calls > 0
    assert findings == [], "\n".join(findings)
