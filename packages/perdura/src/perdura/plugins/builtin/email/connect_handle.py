"""The Agent surface of one asynchronous email connection attempt.

``comms.email.connect`` starts the attempt and answers an ``EmailConnectHandle``
before any network exchange; the connected ``EmailHandle`` is read from that
Handle's ``await``. A pending or failed ``EmailHandle`` is therefore
unrepresentable: every email method on it works because the connection behind
it is already made.
"""

from __future__ import annotations

from typing import ClassVar

from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.tool.async_result import AsyncResultMixin, read_async_result
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.handle import BaseHandle, CancellableMixin
from perdura.abi.tool.handle_status import HandleIdentityKind
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CallableExecutionKind,
    CallableExecutionSpec,
    CancellableProtocol,
    HandleDisclosureTier,
    HandleLifecycleKind,
    HandleMethodExecutorKind,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    ToolEffect,
    ToolGist,
    ToolTier,
    handle_method_contract,
)
from perdura.plugins.builtin.email.tool import EMAIL_TOOL_MODULE, EmailHandle
from perdura.primitive.identities import EmailConnectionId
from pydantic import Field

_CONNECT_OPERATION = "email.connect"
_CONNECT_CANCEL_OPERATION = "email.connect_cancel"


@builtin_handle
class EmailConnectHandle(CancellableMixin, AsyncResultMixin, BaseHandle):
    """Handle for one email connection being made in the background."""

    operation_id: OperationId = Field(frozen=True)
    connect_id: str = Field(frozen=True)
    name: str = Field(frozen=True)
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.EMAIL_CONNECT,
        handle_type="EmailConnectHandle",
        tier=HandleDisclosureTier.CHAIN,
        description=(
            "Await or cancel one email connection attempt: await handle returns "
            "the connected EmailHandle; a refused login raises OperationFailed."
        ),
        visible_prefix=f"{EMAIL_TOOL_MODULE}.connect",
        resource_type="email",
        identity_fields=("operation_id", "connect_id", "name"),
        lifecycle_kind=HandleLifecycleKind.DURABLE_CONTROL,
        protocols=(
            AsyncResultProtocol(
                gist=ToolGist.VALUE,
                result_authority=MessageAuthority.RUNTIME,
                return_handle_type="EmailHandle",
            ),
            CancellableProtocol(
                operation=_CONNECT_CANCEL_OPERATION,
                method=handle_method_contract(
                    "cancel",
                    description="Stop this connection attempt before it finishes.",
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({_CONNECT_CANCEL_OPERATION}),
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="name",
                        source=HandleProjectionSource.DETAILS_THEN_IDENTITY,
                    ),
                )
            ),
        ),
    )

    async def _await_result(self) -> EmailHandle:
        result = await read_async_result(self, operation_id=str(self.operation_id))
        if not isinstance(result, dict):
            raise RuntimeError(
                "EmailConnectHandle: expected an object result, "
                f"got {type(result).__name__}"
            )
        row = {str(key): value for key, value in result.items()}
        email_address = row.get("email_address")
        return EmailHandle(
            name=self.name,
            email_address=email_address if isinstance(email_address, str) else "",
            owner_context_id=get_sandbox_ctx().context_id,
            connection_id=EmailConnectionId(str(row.get("connection_id") or "")),
        )


@builtin_tool(module=EMAIL_TOOL_MODULE)
class ConnectTool(Tool):
    contract = tool_contract(
        name="connect",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({_CONNECT_OPERATION}),
        ),
        description="Start connecting a saved account and return EmailConnectHandle at once. Pass only name; repeated connection to that name reuses its saved account. Obtain the EmailHandle with account = await connect_handle.",
        signature="comms.email.connect(name: str) -> EmailConnectHandle",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="EmailConnectHandle",
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self, name: str) -> EmailConnectHandle:
        result = await self._ctx.sys_call(_CONNECT_OPERATION, {"name": name})
        if not isinstance(result, dict):
            raise RuntimeError(
                "comms.email.connect: expected a metadata object from email.connect"
            )
        row = {str(key): value for key, value in result.items()}
        return EmailConnectHandle(
            operation_id=OperationId(str(row.get("operation_id") or "")),
            connect_id=str(row.get("connect_id") or ""),
            name=str(row.get("name") or name),
        )


__all__ = ["ConnectTool", "EmailConnectHandle"]
