"""A ledger whose operations read files and execution facts through their context."""

from __future__ import annotations

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import get_sandbox_ctx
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
from pydantic import BaseModel, ConfigDict


class LedgerReadTool(Tool):
    contract = tool_contract(
        name="ledger_read",
        description="Read the first line of one ledger file.",
        signature="await ledger_read(path: str) -> str",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"ledger.read"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, path: str) -> object:
        return await get_sandbox_ctx().sys_call("ledger.read", {"path": path})


class LedgerInputsTool(Tool):
    contract = tool_contract(
        name="ledger_inputs",
        description="State the files this execution was given.",
        signature="await ledger_inputs() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"ledger.inputs"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> object:
        return await get_sandbox_ctx().sys_call("ledger.inputs", {})


class LedgerRootsTool(Tool):
    contract = tool_contract(
        name="ledger_roots",
        description="State the read-only folders this execution was given.",
        signature="await ledger_roots() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"ledger.roots"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> object:
        return await get_sandbox_ctx().sys_call("ledger.roots", {})


class LedgerProfileTool(Tool):
    contract = tool_contract(
        name="ledger_profile",
        description="State where this execution may write.",
        signature="await ledger_profile() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"ledger.profile"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> object:
        return await get_sandbox_ctx().sys_call("ledger.profile", {})


class LedgerEntryTool(Tool):
    contract = tool_contract(
        name="ledger_entry",
        description="State under which key this execution keeps its entries.",
        signature="await ledger_entry() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"ledger.entry"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> object:
        return await get_sandbox_ctx().sys_call("ledger.entry", {})


class _Call(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    arguments: JsonObject


class LedgerDriver:
    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "ledger.read",
                cls._read,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
            kernel_op(
                "ledger.inputs",
                cls._inputs,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
            kernel_op(
                "ledger.roots",
                cls._roots,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
            kernel_op(
                "ledger.profile",
                cls._profile,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
            kernel_op(
                "ledger.entry",
                cls._entry,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(item.bind_to(self) for item in self.operation_declarations())

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        run = {
            "ledger.read": self._read,
            "ledger.inputs": self._inputs,
            "ledger.roots": self._roots,
            "ledger.profile": self._profile,
            "ledger.entry": self._entry,
        }[str(context.request.name)]

        async def execute(call: _Call, current: StepKernelCtx) -> object:
            return await run(call.arguments, current)

        return PreparedEffect(
            provider_input=_Call(arguments=arguments), _execute=execute, requirements=()
        )

    async def shutdown(self) -> None:
        return None

    async def _read(self, arguments: JsonObject, context: StepKernelCtx) -> str:
        async with context.filesystem_target(str(arguments["path"])) as (target, route):
            return target.read_bytes(route, limit=4096).decode().splitlines()[0]

    async def _inputs(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> JsonObject:
        del arguments
        return {"inputs": len(context.input_resource_ids)}

    async def _roots(self, arguments: JsonObject, context: StepKernelCtx) -> JsonObject:
        del arguments
        return {"roots": len(context.readonly_resource_roots)}

    async def _profile(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> JsonObject:
        del arguments
        profile = context.effective_sandbox_profile
        return {
            "workdir_is_writable": str(context.workdir)
            in [str(root) for root in profile.file_write_roots],
            "allow_network": profile.network,
        }

    async def _entry(self, arguments: JsonObject, context: StepKernelCtx) -> JsonObject:
        del arguments
        return {
            "run": f"run-{context.run_id[:12]}",
            "step": f"step-{context.step_id[:12]}",
        }


def build_driver(ctx: PluginRuntimeContext) -> LedgerDriver:
    del ctx
    return LedgerDriver()


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(
                LedgerReadTool,
                LedgerInputsTool,
                LedgerRootsTool,
                LedgerProfileTool,
                LedgerEntryTool,
            ),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_driver"
                    ),
                    LedgerDriver.operation_declarations(),
                ),
            ),
        )
    )
