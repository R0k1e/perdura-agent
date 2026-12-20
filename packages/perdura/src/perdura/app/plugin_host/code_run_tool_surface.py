"""The Tools and Handle methods code running in a Context can call.

A CodeRun's process links the Tools named here and its Host accepts the
operations named here. The prompt's catalog is projected from the same
selection, so the model reads about a call exactly when its code can make it.
"""

import re

from perdura.abi.execution.context_operations import ContextHostOperation
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    InteractionOperation,
    OperationOperation,
)
from perdura.abi.notice.agent_context import (
    AgentCapability,
    AgentCapabilityMember,
    AgentCapabilityMemberKind,
)
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.tool.catalog import (
    project_callable_capabilities,
    reachable_handle_specs,
)
from perdura.abi.tool.documentation_snapshot import ToolDocsSnapshot
from perdura.abi.tool.specification import HandleSpec, ModuleTier, ToolSpec
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.kernel.context.resolution import ResolvedContext

_MODULES = frozenset({"events", "events.source.timer"})
_TOOLS = frozenset(
    {
        "agents.create",
        "events.source.messages",
        "events.source.work_item",
        "web.download",
        "work.create",
        "workspace.open",
    }
)
CODE_RUN_OPERATIONS = frozenset(
    {
        "web.download",
        "web.download_cancel",
        "work.cancel",
        "work.complete",
        "work.create",
        "work.start",
        "work.update",
        ChannelOperation.MESSAGES.value,
        ChannelOperation.SEND.value,
        ChannelOperation.THREAD.value,
        ContextHostOperation.CREATE.value,
        ContextHostOperation.DELEGATE.value,
        ContextHostOperation.HISTORY.value,
        ContextHostOperation.OPEN.value,
        ContextHostOperation.SEND.value,
        EventOperation.CANCEL.value,
        EventOperation.LIST.value,
        EventOperation.REGISTER.value,
        EventOperation.RESUME.value,
    }
)
"""The recorded operations of Handle methods a CodeRun's Host carries out."""

CODE_RUN_INTERNAL_OPERATIONS = frozenset(
    {
        *(operation.value for operation in InteractionOperation),
        ContextHostOperation.CAPABILITIES.value,
        OperationOperation.RESULT_READ.value,
    }
)
"""Those behind ``me`` and behind a Handle, which no catalog entry names."""

# Handle types code receives from ``me`` instead of from a Tool.
_RECEIVERS = ("ChannelHandle", "CommunicationMessageHandle", "AgentHandle")
_READER_TOOL = "man"
# What ``me`` of a CodeRun does not have, or has with another meaning: its
# ``me.context`` is the context lists, not this Agent's Handle.
_ABSENT_BINDINGS = ("me.context", "me.mailbox", "me.packages")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")


def code_run_tools(tools: tuple[ToolSpec, ...]) -> tuple[ToolSpec, ...]:
    """The Tools among ``tools`` that a CodeRun's process links."""

    return tuple(
        tool
        for tool in tools
        if tool.qualified_name in _TOOLS or tool.module in _MODULES
    )


def _callable_handle(handle: HandleSpec, *, signed: bool) -> HandleSpec:
    """One Handle type with only the methods whose operations are carried out."""

    refused = {
        method.name
        for method in handle.methods
        if not method.kernel_ops <= CODE_RUN_OPERATIONS
    }
    callable_names = tuple(
        method.name
        for method in handle.methods
        if method.name not in refused and method.name != "state"
    )
    return handle.model_copy(
        update={
            "omitted_methods": tuple(sorted({*handle.omitted_methods, *refused})),
            "catalog_signed_methods": callable_names
            if signed
            else tuple(
                name for name in handle.catalog_signed_methods if name in callable_names
            ),
        }
    )


def code_run_tool_docs(
    registry: PluginRegistry, configuration: ResolvedContext
) -> ToolDocsSnapshot:
    """The documentation of exactly what a CodeRun of this Context can call.

    While code has no ``man`` to read a contract with, every name carries its
    signature: a bare name would be one the model cannot use.
    """

    full = registry.build_context_tool_docs_snapshot(configuration)
    tools = code_run_tools(full.tool_specs)
    signed = not any(tool.qualified_name == _READER_TOOL for tool in tools)
    handles = {
        handle.handle_type: _callable_handle(handle, signed=signed)
        for handle in full.handle_specs
    }
    reached = reachable_handle_specs(
        [*(tool.handle_type for tool in tools if tool.handle_type), *_RECEIVERS],
        handles.get,
    )
    nodes = (
        {
            name: node.model_copy(update={"tier": ModuleTier.CONTRACT})
            for name, node in full.module_nodes.items()
        }
        if signed
        else full.module_nodes
    )
    return full.model_copy(
        update={
            "tool_specs": tools,
            "handle_specs": tuple(reached),
            "module_nodes": nodes,
            "absent_modules": {},
        }
    )


def _without_absent_names(text: str, absent: re.Pattern[str]) -> str:
    """The text without each sentence that names a call code cannot make."""

    return "\n".join(
        kept
        for paragraph in text.splitlines()
        if (
            kept := " ".join(
                sentence
                for sentence in _SENTENCE_END.split(paragraph)
                if absent.search(sentence) is None
            )
        )
    )


def _absent_names(
    tools: tuple[ToolSpec, ...], docs: ToolDocsSnapshot
) -> tuple[str, ...]:
    offered = {tool.qualified_name for tool in docs.tool_specs}
    return tuple(
        re.escape(tool.qualified_name) + (r"\b" if tool.module else r"\(")
        for tool in tools
        if tool.qualified_name not in offered
    ) + tuple(re.escape(name) + r"\b" for name in _ABSENT_BINDINGS)


def _absent_siblings(
    module: str, tools: tuple[ToolSpec, ...], docs: ToolDocsSnapshot
) -> tuple[str, ...]:
    """What a module's own text calls by its last name and code cannot use.

    These are the modules beside ``module`` that offer no Tool, and its own
    Tools that are not offered.
    """

    root = module.partition(".")[0] + "."
    modules = {tool.module for tool in docs.tool_specs}
    calls = {tool.qualified_name for tool in docs.tool_specs}
    absent = {
        *(
            name
            for name in {tool.module for tool in tools} - modules
            if name.startswith(root)
        ),
        *(
            tool.qualified_name
            for tool in tools
            if tool.module == module and tool.qualified_name not in calls
        ),
    }
    return tuple(
        rf"\b{re.escape(name.rpartition('.')[2])}\b" for name in sorted(absent)
    )


def code_run_capabilities(
    registry: PluginRegistry,
    docs: ToolDocsSnapshot,
    *,
    module_order: tuple[str, ...] = (),
) -> tuple[AgentCapability, ...]:
    """The catalog of one CodeRun tool surface.

    A description is written for the whole Tool surface. A sentence that
    names a call outside this one is left out with it.
    """

    registered = tuple(registry.iter_tool_specs())
    names = _absent_names(registered, docs)
    calls = re.compile("|".join(names))

    def described(
        member: AgentCapabilityMember, absent: re.Pattern[str]
    ) -> AgentCapabilityMember:
        return member.model_copy(
            update={
                "description": None
                if member.description is None
                else _without_absent_names(member.description, absent),
                "members": tuple(described(item, calls) for item in member.members),
            }
        )

    rows: list[AgentCapability] = []
    for item in project_callable_capabilities(docs, module_order=module_order):
        if item.name in _ABSENT_BINDINGS:
            continue
        absent = re.compile(
            "|".join((*names, *_absent_siblings(item.name, registered, docs)))
        )
        rows.append(
            item.model_copy(
                update={
                    "description": _without_absent_names(item.description, absent),
                    "members": tuple(
                        described(
                            member,
                            calls
                            if member.kind is AgentCapabilityMemberKind.HANDLE
                            else absent,
                        )
                        for member in item.members
                    ),
                }
            )
        )
    return tuple(rows)


__all__ = [
    "CODE_RUN_INTERNAL_OPERATIONS",
    "CODE_RUN_OPERATIONS",
    "code_run_capabilities",
    "code_run_tool_docs",
    "code_run_tools",
]
