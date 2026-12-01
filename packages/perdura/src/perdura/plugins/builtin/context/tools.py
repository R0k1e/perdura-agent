"""Agent delegation and the Personal workspace entry."""

import os

from perdura.abi.execution.context_operations import (
    ContextCreateReceipt,
    ContextCreateRequest,
    ContextHostOperation,
)
from perdura.abi.execution.python_value import require_python_return_contract
from perdura.abi.execution.return_contract_excerpt import return_contract_excerpt
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.agent_handle import AgentHandle
from perdura.abi.tool.availability import PERSONAL_ONLY, WORKERS_ONLY
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.registration import builtin_tool
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolEffect,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from pydantic import TypeAdapter

_JSON = TypeAdapter(JsonObject)


class _AgentCreation(Tool):
    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def _create(
        self,
        operation: ContextHostOperation,
        goal: str,
        args: dict[str, object] | None,
        returns: type[object] | TypeAdapter[object] | None,
        files: list[str] | None,
        *,
        folder: str | None = None,
        model: str | None = None,
    ) -> AgentHandle:
        contract = (
            require_python_return_contract(returns) if returns is not None else None
        )
        arguments = {} if args is None else args
        if not isinstance(arguments, dict) or any(
            not isinstance(key, str) for key in arguments
        ):
            raise ValueError("Agent arguments must be a string-keyed mapping")
        request = ContextCreateRequest(
            goal=goal,
            files=tuple(files or ()),
            folder=folder,
            model_id=model,
            arguments_transfer=self._ctx.export_python_value(arguments),
            arguments_excerpt=self._ctx.value_excerpt(arguments) if arguments else None,
            return_contract_excerpt=return_contract_excerpt(contract)
            if contract is not None
            else None,
            return_contract_transfer=self._ctx.export_python_value(contract)
            if contract is not None
            else None,
        )
        receipt = ContextCreateReceipt.model_validate(
            await self._ctx.sys_call(
                operation.value, _JSON.validate_python(request.model_dump(mode="json"))
            )
        )
        return AgentHandle(
            context_id=receipt.context_id,
            operation_id=receipt.operation_id,
            goal=goal,
            parent_context_id=self._ctx.context_id,
        )


@builtin_tool(module="agents")
class AgentCreateTool(_AgentCreation):
    contract = tool_contract(
        name="create",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.CREATE.value}),
        ),
        description="Create a child sharing your workspace and memory, with its own conversation and empty Python namespace. args and returns are optional and fixed at creation. Supply relevant inputs explicitly; the child does not inherit your conversation or variables. Read its returned goal value with child.result(); shared file writes and sent messages are separate from that return. files is a list of distinct absolute paths. The child has its own me.agentdir; me.workspace is shared and me.userdir is the readable Personal directory.",
        signature="await agents.create(goal: str, *, args: dict[str, object] | None = None, returns: type | TypeAdapter | None = None, files: list[str] | None = None) -> AgentHandle",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="AgentHandle",
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(
        self,
        goal: str,
        *,
        args: dict[str, object] | None = None,
        returns: type[object] | TypeAdapter[object] | None = None,
        files: list[str] | None = None,
    ) -> AgentHandle:
        return await self._create(
            ContextHostOperation.CREATE, goal, args, returns, files
        )


@builtin_tool(module="workspace")
class WorkspaceOpenTool(_AgentCreation):
    contract = tool_contract(
        name="open",
        availability=PERSONAL_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.OPEN.value}),
        ),
        description="Give a continuing or coordinated project goal its own workspace: a reminder, recurring brief, watch, or project whose state and progress must continue beyond the exchange. One thing is one workspace; output format does not decide ownership. Pass the goal as requested and what it is for; the workspace decides how to reach it. The workspace owns its directory, conversation, namespace, WorkItems, subscriptions and results. Keep the returned AgentHandle for state, messages and history. Each goal outcome of the workspace, a later one after it reopens too, and each result it delivers reach your Mailbox, and start a turn when yours has ended. folder is an existing Host folder for the workspace to work in: its directory and cwd, with its memory in the folder's .perdura/memory. The person approves the folder on a card before the workspace opens; a refused or denied folder opens nothing. model is a configured model id for the workspace; an unknown id is refused with the available ones.",
        signature="await workspace.open(goal: str, *, files: list[str] | None = None, folder: str | os.PathLike[str] | None = None, model: str | None = None) -> AgentHandle",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="AgentHandle",
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(
        self,
        goal: str,
        *,
        files: list[str] | None = None,
        folder: str | os.PathLike[str] | None = None,
        model: str | None = None,
    ) -> AgentHandle:
        if folder is not None and not isinstance(folder, str | os.PathLike):
            raise TypeError("workspace.open: folder must be a path string or Path")
        path = None if folder is None else os.fspath(folder)
        if path is not None and (not isinstance(path, str) or not path.strip()):
            raise ValueError("workspace.open: folder must name a folder")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ValueError("workspace.open: model must be a configured model id")
        return await self._create(
            ContextHostOperation.OPEN,
            goal,
            None,
            None,
            files,
            folder=path,
            model=model,
        )


@builtin_tool(module="workspace")
class WorkspaceListTool(Tool):
    contract = tool_contract(
        name="list",
        availability=PERSONAL_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({ContextHostOperation.LIST.value}),
        ),
        description="List your open workspaces as AgentHandles; include_archived=True also lists closing and closed ones. Read lifecycle through state(). Perdura archives a returned workspace when it has no running work, open WorkItem, subscription, human wait or app; an open browser does not retain it. A message reopens an automatically archived workspace. reopen() reopens any archived workspace and the Agents its archive stopped; no revision is required.",
        signature="await workspace.list(*, include_archived: bool = False) -> list[AgentHandle]",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE_COLLECTION,
        gist=ToolGist.VALUE,
        handle_type="AgentHandle",
        effect=ToolEffect.OBSERVE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, *, include_archived: bool = False) -> list[AgentHandle]:
        result = _JSON.validate_python(
            await self._ctx.sys_call(
                ContextHostOperation.LIST.value,
                {"include_archived": include_archived},
            )
        )
        return TypeAdapter(list[AgentHandle]).validate_python(result["items"])
