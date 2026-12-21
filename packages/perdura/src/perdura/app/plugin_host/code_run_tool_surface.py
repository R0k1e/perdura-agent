"""The Tools and Handles code running in a Context can call.

Code can use every Tool the Context offers except the ones listed here, each
with what the Agent does instead. A line goes when its part is there. A
CodeRun's process, its Host, its ``man`` and the prompt's catalog all read
this one selection, so each names exactly what code can call.
"""

import re

from perdura.abi.notice.agent_context import AgentCapability
from perdura.abi.tool.catalog import (
    project_callable_capabilities,
    reachable_handle_specs,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.specification import ToolSpec
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.context.resolution import ResolvedContext

# A Tool, or a module with everything below it.
_ABSENT = {
    "suspend": "Code simply ends; a new message starts the next inference.",
    **dict.fromkeys(
        ("shell.new_session", "shell.sudo"),
        "Code has no shell session yet; await shell.external(argv) runs one command.",
    ),
    "browser": "Code has no browser yet; web.request and web.search read pages.",
    "mcp": "Code cannot reach MCP servers yet.",
    **dict.fromkeys(
        ("events.source.file", "events.source.webhook", "events.webhook"),
        "Code cannot subscribe to files or webhooks yet; "
        "timers, messages and WorkItems are available.",
    ),
    **dict.fromkeys(
        (
            "comms.email",
            "comms.feishu",
            "comms.list_configured",
            "comms.telegram",
            "comms.weixin",
        ),
        "Code cannot set up an account yet; a person adds one in the settings.",
    ),
}
# What ``me`` of a CodeRun does not have, or has with another meaning: its
# ``me.context`` is the context lists, not this Agent's Handle.
_ABSENT_BINDINGS = ("me.context", "me.mailbox", "me.packages")
# Handle types code receives from ``me`` instead of from a Tool.
_RECEIVERS = ("ChannelHandle", "CommunicationMessageHandle", "AgentHandle")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
_ABSENT_NAMES = re.compile(
    "|".join(
        rf"\b{re.escape(name)}" + (r"\(" if name == "suspend" else r"\b")
        for name in (*_ABSENT, *_ABSENT_BINDINGS)
    )
)


def _is_absent(tool: ToolSpec) -> bool:
    name = tool.qualified_name
    return any(name == absent or name.startswith(f"{absent}.") for absent in _ABSENT)


def code_run_tool_docs(
    registry: PluginRegistry, configuration: ResolvedContext
) -> ToolDocsSnapshot:
    """The documentation of exactly what a CodeRun of this Context can call."""

    full = registry.build_context_tool_docs_snapshot(configuration)
    tools = tuple(tool for tool in full.tool_specs if not _is_absent(tool))
    bindings = {
        binding.contract.handle_type: binding
        for binding in registry.iter_handle_classes()
    }
    declared = {
        handle.handle_type: bindings[handle.handle_type].native_contract(handle)
        if handle.handle_type in bindings
        else handle
        for handle in full.handle_specs
    }
    reached = reachable_handle_specs(
        [*(tool.handle_type for tool in tools if tool.handle_type), *_RECEIVERS],
        declared.get,
    )
    return full.model_copy(
        update={
            "tool_specs": tuple(
                tool.model_copy(
                    update={"description": _without_absent_names(tool.description)}
                )
                for tool in tools
            ),
            "module_docs": {
                name: docs.model_copy(
                    update={
                        "prompt_summary": _without_absent_names(docs.prompt_summary),
                        "info_doc": _without_absent_names(docs.info_doc),
                    }
                )
                for name, docs in full.module_docs.items()
            },
            "handle_specs": tuple(reached),
            "absent_names": _ABSENT,
        }
    )


def absent_operations(registry: PluginRegistry) -> frozenset[str]:
    """The operations only a Tool or Handle that code does not have performs."""

    tools = tuple(registry.iter_tool_specs())
    declared = {handle.handle_type: handle for handle in registry.list_handle_specs()}

    def performed(selected: tuple[ToolSpec, ...], *receivers: str) -> set[str]:
        handles = reachable_handle_specs(
            [*(tool.handle_type for tool in selected if tool.handle_type), *receivers],
            declared.get,
        )
        calls = (
            *(tool.execution.kernel_ops for tool in selected if tool.execution),
            *(method.kernel_ops for handle in handles for method in handle.methods),
        )
        return {name for names in calls for name in names}

    return frozenset(
        performed(tuple(tool for tool in tools if _is_absent(tool)))
        - performed(tuple(tool for tool in tools if not _is_absent(tool)), *_RECEIVERS)
    )


def _without_absent_names(text: str) -> str:
    """The text without each sentence that names a call code cannot make."""

    return "\n".join(
        kept
        for paragraph in text.splitlines()
        if (
            kept := " ".join(
                sentence
                for sentence in _SENTENCE_END.split(paragraph)
                if _ABSENT_NAMES.search(sentence) is None
            )
        )
    )


def code_run_capabilities(
    docs: ToolDocsSnapshot, *, module_order: tuple[str, ...] = ()
) -> tuple[AgentCapability, ...]:
    """The prompt catalog of one CodeRun tool surface."""

    return tuple(
        item
        for item in project_callable_capabilities(docs, module_order=module_order)
        if item.name not in _ABSENT_BINDINGS
    )


__all__ = ["absent_operations", "code_run_capabilities", "code_run_tool_docs"]
