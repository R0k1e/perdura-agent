"""Tools that use the code process they run in, as the built-in ones do."""

from __future__ import annotations

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.python_value import HandleIdentityField, HandleResultRef
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.context import PluginContext
from perdura.abi.plugin.declarations import PluginToolSurfaceDeclaration
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)


def _local(name: str, signature: str, description: str):
    return tool_contract(
        name=name,
        description=description,
        signature=signature,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )


class NotebookModeTool(Tool):
    contract = _local(
        "notebook_mode",
        "await notebook_mode() -> str",
        "State whether an Agent Step or managed code calls this.",
    )

    async def __call__(self) -> str:
        return str(get_sandbox_ctx().execution_mode)


class NotebookCopyTool(Tool):
    contract = _local(
        "notebook_copy",
        "await notebook_copy(value: object) -> object",
        "Hand one Python value over and take it back.",
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, value: object) -> object:
        transfer = self._ctx.export_python_value(value)
        return await self._ctx.import_python_value(transfer)


class NotebookHandleTool(Tool):
    contract = _local(
        "notebook_handle",
        "await notebook_handle(reference: dict[str, object]) -> str",
        "Restore one Handle from its stored reference and name its type.",
    )

    async def __call__(self, reference: dict[str, object]) -> str:
        handle = get_sandbox_ctx().restore_local_handle(
            HandleResultRef.model_validate(reference)
        )
        return type(handle).__name__


class NotebookSameHandleTool(Tool):
    contract = _local(
        "notebook_same_handle",
        "await notebook_same_handle(handle: object) -> dict[str, object]",
        "Restore the Handle that one reference names.",
    )

    async def __call__(self, handle: BaseHandle) -> dict[str, object]:
        reference = HandleResultRef(
            handle_type=type(handle).__name__,
            identity=tuple(
                HandleIdentityField(name=name, value=value)
                for name, value in handle.identity_data().items()
            ),
        )
        restored = get_sandbox_ctx().restore_local_handle(reference)
        return {
            "type": type(restored).__name__,
            "same": restored.identity_data() == handle.identity_data(),
        }


class NotebookWorkTool(Tool):
    contract = _local(
        "notebook_work",
        "await notebook_work(item_id: str) -> bool",
        "Mark one piece of work as begun and ended.",
    )

    async def __call__(self, item_id: str) -> bool:
        context = get_sandbox_ctx()
        context.mark_work_item_started(item_id)
        context.mark_work_item_terminal(item_id)
        return True


class NotebookMessageTool(Tool):
    contract = _local(
        "notebook_message",
        "await notebook_message(message_id: str) -> str",
        "Read one message of this Step by its id.",
    )

    async def __call__(self, message_id: str) -> str:
        seen = get_sandbox_ctx().visible_message(message_id)
        if seen is None:
            return "no such message"
        if seen.meta["message_id"] != message_id:
            raise ValueError("another message")
        return str(seen.gist)


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(
                NotebookModeTool,
                NotebookCopyTool,
                NotebookHandleTool,
                NotebookSameHandleTool,
                NotebookWorkTool,
                NotebookMessageTool,
            )
        )
    )
