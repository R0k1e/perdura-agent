"""Background jobs with the shared result reader and with one of their own."""

from __future__ import annotations

import asyncio
from typing import ClassVar

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.run_owned_operations import require_run_owned_operations
from perdura.abi.execution.syscall import SyscallResult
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
from perdura.abi.tool.async_result import (
    read_async_result,
)
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.gist import digest_outcome
from perdura.abi.tool.handle import BaseHandle, HandleTool, ResultCapability
from perdura.abi.tool.handle_ready import (
    HandleCompletionWithResult,
    HandleIdentityKind,
    HandleOperationSubmission,
    RuntimeInstallIdentity,
)
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CallableExecutionKind,
    CallableExecutionSpec,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
    handle_method_contract,
)
from perdura.primitive.identities import OperationId
from pydantic import BaseModel, ConfigDict, Field


class DigestHandle(ResultCapability, BaseHandle):
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="DigestHandle",
        tier=HandleDisclosureTier.RESIDENT,
        description="A job whose result this package reads itself.",
        native_identity_kind=HandleIdentityKind.RUNTIME_INSTALL,
        visible_prefix="released_digest",
        resource_type="released_digest",
        identity_fields=("operation_id", "job_id"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description="Read the report once its job has ended.",
                    signature="async def get() -> dict[str, object]",
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.DIGEST,
                    kernel_ops=frozenset({"operation.result.read"}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )

    operation_id: OperationId = Field(frozen=True)
    job_id: str = Field(frozen=True)

    @classmethod
    def result_digest(cls, value: object) -> object:
        return {"report_digest": len(str(value))}

    class get(HandleTool):
        async def __call__(self) -> object:
            handle = self._handle
            if not isinstance(handle, DigestHandle):
                raise TypeError("DigestHandle.get called on another Handle")
            value = await read_async_result(
                handle, operation_id=str(handle.operation_id)
            )
            return digest_outcome({"report": value}, DigestHandle.result_digest)


class DigestStartTool(Tool):
    contract = tool_contract(
        name="digest_start",
        description="Start one job that ends after the seconds.",
        signature="await digest_start(job_id: str, seconds: float = 0.0) -> DigestHandle",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"readers.start"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="DigestHandle",
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, job_id: str, seconds: float = 0.0) -> DigestHandle:
        started = await get_sandbox_ctx().sys_call(
            "readers.start", {"job_id": job_id, "seconds": seconds}
        )
        return DigestHandle(operation_id=OperationId(str(started)), job_id=job_id)


class _Call(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    arguments: JsonObject


class JobsDriver:
    def __init__(self) -> None:
        self._running: set[asyncio.Task[None]] = set()

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "readers.start",
                cls._start,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(item.bind_to(self) for item in self.operation_declarations())

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        run = {"readers.start": self._start}[str(context.request.name)]

        async def execute(call: _Call, current: StepKernelCtx) -> object:
            return await run(call.arguments, current)

        return PreparedEffect(
            provider_input=_Call(arguments=arguments), _execute=execute, requirements=()
        )

    async def shutdown(self) -> None:
        for task in tuple(self._running):
            task.cancel()

    async def _start(self, arguments: JsonObject, context: StepKernelCtx) -> str:
        operations = require_run_owned_operations(context)
        job_id = str(arguments["job_id"])
        seconds = float(str(arguments["seconds"]))
        operation_id = OperationId(f"handle:readers:{context.context_id}:{job_id}")
        identity = RuntimeInstallIdentity(install_id=job_id, requirements=("job",))
        await operations.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation="readers.start",
                timeout_seconds=600.0,
            )
        )

        async def finish() -> None:
            await asyncio.sleep(seconds)
            await operations.complete_handle_operation(
                HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation="readers.start",
                    result=SyscallResult(value=f"result-of-{job_id}"),
                )
            )

        task = asyncio.create_task(finish())
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return str(operation_id)


def build_driver(ctx: PluginRuntimeContext) -> JobsDriver:
    del ctx
    return JobsDriver()


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(DigestStartTool,),
            handles=(DigestHandle,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_driver"
                    ),
                    JobsDriver.operation_declarations(),
                ),
            ),
        )
    )
