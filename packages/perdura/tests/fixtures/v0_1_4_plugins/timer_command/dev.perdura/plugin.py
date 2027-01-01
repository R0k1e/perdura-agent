"""Written for v0.1.4: asks the Host whether a timer started a command."""

from __future__ import annotations

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.context import PluginContext, PluginRuntimeContext
from perdura.abi.plugin.declarations import (
    PluginToolSurfaceDeclaration,
    kernel_registrar_document,
)
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict

OPERATION = "timer_command.by_a_timer"


class ByATimerTool(Tool):
    contract = tool_contract(
        name="by_a_timer",
        description="Fail unless a timer started this command.",
        signature="await by_a_timer(operation_id: str) -> bool",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL, kernel_ops=frozenset({OPERATION})
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, operation_id: str) -> bool:
        answer = await get_sandbox_ctx().sys_call(
            OPERATION, {"operation_id": operation_id}
        )
        return answer is True


class Request(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: str


async def _ask(request: Request, context: StepKernelCtx) -> bool:
    await require_run_owned_operations(context).require_subscription_spawn(
        OperationId(request.operation_id)
    )
    return True


class Provider:
    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                OPERATION,
                cls._unprepared,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(item.bind_to(self) for item in self.operation_declarations())

    async def _unprepared(self, arguments: JsonObject, context: StepKernelCtx) -> None:
        raise RuntimeError(f"{OPERATION} runs only as a prepared operation")

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        return PreparedEffect(
            provider_input=Request.model_validate(arguments),
            _execute=_ask,
            requirements=(),
        )

    async def shutdown(self) -> None:
        return None


def build(ctx: PluginRuntimeContext) -> Provider:
    return Provider()


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(ByATimerTool,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build"
                    ),
                    Provider.operation_declarations(),
                ),
            ),
        )
    )
