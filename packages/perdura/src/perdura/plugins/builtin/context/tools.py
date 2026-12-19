"""Agent delegation and the Personal workspace entry."""

import os

from perdura.abi.execution.context_operations import (
    ContextCreateOptions,
    ContextCreateReceipt,
    ContextFolderApprovalPending,
    ContextHostOperation,
)
from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.interaction_protocol import InteractionIntent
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
_CREATED: TypeAdapter[ContextCreateReceipt | ContextFolderApprovalPending] = (
    TypeAdapter(ContextCreateReceipt | ContextFolderApprovalPending)
)


class _AgentCreation(Tool):
    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def _create(
        self,
        operation: ContextHostOperation,
        instructions: str,
        *,
        folder: str | None = None,
        model: str | None = None,
    ) -> AgentHandle:
        if not isinstance(instructions, str) or not instructions.strip():
            raise ValueError("An Agent is created with its instructions")
        request = ContextCreateOptions(
            instructions=instructions, folder=folder, model_id=model
        )
        receipt = await self._submit(operation, request)
        while isinstance(receipt, ContextFolderApprovalPending):
            await self._ctx.sys_call(
                InteractionOperation.GET.value,
                {
                    "request_message_id": str(receipt.folder_approval_id),
                    "interaction_intent": InteractionIntent.APPROVAL.value,
                },
            )
            receipt = await self._submit(
                operation,
                request.model_copy(
                    update={"folder_approval_id": receipt.folder_approval_id}
                ),
            )
        return AgentHandle(
            context_id=receipt.context_id,
            operation_id=receipt.operation_id,
            instructions=instructions,
            parent_context_id=self._ctx.context_id,
        )

    async def _submit(
        self, operation: ContextHostOperation, request: ContextCreateOptions
    ) -> ContextCreateReceipt | ContextFolderApprovalPending:
        return _CREATED.validate_python(
            await self._ctx.sys_call(
                operation.value,
                _JSON.validate_python(request.model_dump(mode="json")),
            )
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
        description="Create a child sharing your workspace and memory, with its own conversation and empty Python namespace. instructions state who the child is and what it answers for; creation gives it no work. The child does not inherit your conversation or variables. The child has its own me.agentdir; me.workspace is shared and me.userdir is the readable Personal directory.",
        signature="await agents.create(instructions: str) -> AgentHandle",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="AgentHandle",
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, instructions: str) -> AgentHandle:
        return await self._create(ContextHostOperation.CREATE, instructions)


@builtin_tool(module="workspace")
class WorkspaceOpenTool(_AgentCreation):
    contract = tool_contract(
        name="open",
        availability=PERSONAL_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset(
                {ContextHostOperation.OPEN.value, InteractionOperation.GET.value}
            ),
        ),
        description="Give a continuing or coordinated project its own workspace: a reminder, recurring brief, watch, or project whose state and progress must continue beyond the exchange. One thing is one workspace; output format does not decide ownership. instructions state what the workspace answers for and what it is for; the workspace decides how to reach it. The workspace owns its directory, conversation, namespace, WorkItems, subscriptions and results. Keep the returned AgentHandle for state, messages and history. Each result it delivers reaches your Mailbox, and starts a turn when yours has ended. folder is an existing Host folder for the workspace to work in: its directory and cwd, with its memory in the folder's .perdura/memory. The person approves the folder on a card before the workspace opens; a refused or denied folder opens nothing. model is a configured model id for the workspace; an unknown id is refused with the available ones.",
        signature="await workspace.open(instructions: str, *, folder: str | os.PathLike[str] | None = None, model: str | None = None) -> AgentHandle",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="AgentHandle",
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(
        self,
        instructions: str,
        *,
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
            instructions,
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
        description="List your open workspaces as AgentHandles; include_archived=True also lists closing and closed ones. Read lifecycle through state(). A message reopens a workspace Perdura archived; one the person archived stays closed. reopen() reopens any archived workspace and the Agents its archive stopped; no revision is required.",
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
