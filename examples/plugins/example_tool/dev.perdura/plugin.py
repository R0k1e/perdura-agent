from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.context import (
    PluginContext,
    PluginRuntimeContext,
    PluginSecretService,
)
from perdura.abi.plugin.declarations import (
    PluginToolSurfaceDeclaration,
    kernel_registrar_document,
)
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    kernel_op,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.tool.control_status import ControlState, control_status
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.handle import HandleTool, SessionHandle
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
    handle_method_contract,
)
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class ExampleTool(Tool):
    contract = tool_contract(
        name="example_status",
        description="Report whether setup-managed config is present.",
        signature="await example_status() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"example_tool.status"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> JsonObject:
        return TypeAdapter(JsonObject).validate_python(
            await get_sandbox_ctx().sys_call("example_tool.status", {})
        )


class ExampleSessionHandle(SessionHandle):
    connection_name: str = Field(frozen=True)

    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="ExampleSessionHandle",
        tier=HandleDisclosureTier.RESIDENT,
        description="A reusable example session handle.",
        visible_prefix="example_session",
        resource_type="example_tool_session",
        identity_fields=("connection_name",),
        custom_methods=(
            handle_method_contract(
                "close",
                description="Release the example session lease.",
                signature="async def close() -> ControlStatusDict",
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.VALUE,
                gist=ToolGist.VALUE,
                kernel_ops=frozenset({"example_tool.close"}),
                result_authority=MessageAuthority.RUNTIME,
            ),
        ),
    )

    class close(HandleTool):
        async def __call__(self) -> JsonObject:
            await get_sandbox_ctx().sys_call(
                "example_tool.close",
                self._handle.identity_data(),
            )
            return control_status(ControlState.CLOSED)


class ExampleConnectTool(Tool):
    contract = tool_contract(
        name="example_connect",
        description="Return a reusable example session handle.",
        signature="await example_connect(connection_name: str = 'main') -> ExampleSessionHandle",
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="ExampleSessionHandle",
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self, connection_name: str = "main") -> ExampleSessionHandle:
        return ExampleSessionHandle(connection_name=connection_name)


class StatusRequest(BaseModel):
    """The checked arguments of example_status(): it takes none."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class CloseRequest(BaseModel):
    """The session that close() releases."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    connection_name: str


class ExampleDriver:
    def __init__(self, secrets: PluginSecretService) -> None:
        self._secrets = secrets

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "example_tool.status",
                cls._status,
                prepare=KernelPreparationBinding(cls._prepare_status, owner_type=cls),
                ceiling=SyscallCeiling.LOCAL,
            ),
            kernel_op(
                "example_tool.close",
                cls._close,
                prepare=KernelPreparationBinding(cls._prepare_close, owner_type=cls),
                ceiling=SyscallCeiling.LOCAL,
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _prepare_status(
        self, arguments: JsonObject, context: object
    ) -> PreparedEffect[StatusRequest]:
        """Check the arguments and name the permissions the call needs: none."""

        del context
        return PreparedEffect(
            StatusRequest.model_validate(arguments), self._status, requirements=()
        )

    async def _status(self, request: StatusRequest, context: object) -> JsonObject:
        del request, context
        return {"configured": self._secrets.configured("EXAMPLE_API_KEY")}

    async def _prepare_close(
        self, arguments: JsonObject, context: object
    ) -> PreparedEffect[CloseRequest]:
        """Check the arguments and name the permissions the call needs: none."""

        del context
        return PreparedEffect(
            CloseRequest.model_validate(arguments), self._close, requirements=()
        )

    async def _close(self, request: CloseRequest, context: object) -> None:
        # This example has no external connection or lease to release.
        del request, context


def build_example_driver(ctx: PluginRuntimeContext) -> ExampleDriver:
    return ExampleDriver(ctx.secrets)


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(ExampleTool, ExampleConnectTool),
            handles=(ExampleSessionHandle,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_example_driver"
                    ),
                    ExampleDriver.operation_declarations(),
                ),
            ),
        )
    )
