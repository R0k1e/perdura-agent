from __future__ import annotations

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
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter


class ExampleConfigStateTool(Tool):
    contract = tool_contract(
        name="config_state",
        description="Return config and secret field status.",
        signature="await config_state() -> dict[str, object]",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"example_config.state"}),
        ),
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        tier=ToolTier.SIGNED,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> JsonObject:
        return TypeAdapter(JsonObject).validate_python(
            await get_sandbox_ctx().sys_call("example_config.state", {})
        )


class ConfigStateRequest(BaseModel):
    """The checked arguments of config_state(): it takes none."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class ExampleConfigDriver:
    def __init__(self, secrets: PluginSecretService) -> None:
        self._secrets = secrets

    @classmethod
    def operation_declarations(cls) -> tuple[KernelOperationRegistration, ...]:
        return (
            kernel_op(
                "example_config.state",
                cls._state,
                prepare=KernelPreparationBinding(cls._prepare_state, owner_type=cls),
                ceiling=SyscallCeiling.LOCAL,
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _prepare_state(
        self, arguments: JsonObject, context: object
    ) -> PreparedEffect[ConfigStateRequest]:
        """Check the arguments and name the permissions the call needs: none."""

        del context
        return PreparedEffect(
            ConfigStateRequest.model_validate(arguments), self._state, requirements=()
        )

    async def _state(self, request: ConfigStateRequest, context: object) -> JsonObject:
        del request, context
        api_key = (
            self._secrets.read("EXAMPLE_API_KEY")
            if self._secrets.configured("EXAMPLE_API_KEY")
            else ""
        )
        return {
            "api_key_configured": bool(api_key),
            "region_configured": self._secrets.configured("EXAMPLE_REGION"),
        }


def build_config_driver(ctx: PluginRuntimeContext) -> ExampleConfigDriver:
    return ExampleConfigDriver(ctx.secrets)


def register(ctx: PluginContext) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            tools=(ExampleConfigStateTool,),
            kernel_op_registrars=(
                kernel_registrar_document(
                    PluginCallableReference(
                        module="dev.perdura/plugin.py", attribute="build_config_driver"
                    ),
                    ExampleConfigDriver.operation_declarations(),
                ),
            ),
        )
    )
