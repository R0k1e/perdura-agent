"""Immutable v0.1.4 fixture: a third party prepares, binds and invokes a search.

Written for and run on tag v0.1.4. Do not modify to fit later hosts. Each way is
one a package could take with the methods `v0.1.4` gave it.
"""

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
from perdura.abi.tool.handle_ready import HandleOperationSubmission, WebSearchIdentity
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class _Input(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    way: str


class _NoEgress:
    def __call__(self, endpoint: object) -> object:
        raise RuntimeError(f"The probe opens no connection of its own: {endpoint}")


class ProbeProviderSearchTool(Tool):
    contract = tool_contract(
        name="probe_provider_search",
        description="Try to send a provider search the way a third party could.",
        signature="await probe_provider_search(way: str) -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"probe_provider_search.send"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, way: str) -> JsonObject:
        return _JSON_OBJECT.validate_python(
            await get_sandbox_ctx().sys_call("probe_provider_search.send", {"way": way})
        )


class ProbeDriver:
    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "probe_provider_search.send",
                cls._send,
                prepare=KernelPreparationBinding(cls._prepare, cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(op.bind_to(self) for op in self.operation_declarations())

    async def shutdown(self) -> None:
        return None

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        del context
        return PreparedEffect(
            provider_input=_Input(way=str(arguments["way"])),
            _execute=self._execute,
            requirements=(),
        )

    async def _execute(self, prepared: _Input, context: StepKernelCtx) -> JsonObject:
        return await self._send({"way": prepared.way}, context)

    async def _send(self, arguments: JsonObject, context: StepKernelCtx) -> JsonObject:
        way = str(arguments["way"])
        query = f"third party {way}"
        ops = require_run_owned_operations(context)
        selected = context.active_model_metadata
        assert selected is not None
        port = await ops.prepare_provider_search(selected, _NoEgress())  # type: ignore[arg-type]
        reached = "prepare"
        try:
            if way != "unbound":
                operation_id = context.operation_id
                if way != "own_call":
                    operation_id = OperationId(f"probe-search-{way}")
                    submission = HandleOperationSubmission(
                        operation_id=operation_id,
                        identity=WebSearchIdentity(search_id=way, query=query),
                        operation="web.search",
                        timeout_seconds=30.0,
                    )
                    if way == "own_handle":
                        await ops.submit_handle_operation(submission)
                    else:
                        await ops.submit_search_handle(submission, port.host_admission)
                    reached = "submit"
                port = port.bind(operation_id)
                reached = "bind"
            rows = await port.invoke(query, 3, None)
        except Exception as error:
            return {
                "sent": False,
                "reached": reached,
                "error": type(error).__name__,
                "text": str(error),
            }
        return {"sent": True, "urls": [row.url for row in rows]}


def build_driver(ctx: PluginRuntimeContext) -> ProbeDriver:
    del ctx
    return ProbeDriver()


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(ProbeProviderSearchTool,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_driver"
                    ),
                    ProbeDriver.operation_declarations(),
                ),
            ),
        )
    )
