"""Written for v0.1.4: gives a timer another interval through the public Command."""

from __future__ import annotations

import time

from perdura.abi.execution.sandbox import ISandboxCtx
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.declaration_document import kernel_registrar_document
from perdura.abi.plugin.declarations import (
    PluginModuleDocsDeclaration,
    PluginToolSurfaceDeclaration,
)
from perdura.abi.plugin.events import (
    UPDATE_EVENT_SUBSCRIPTION,
    EventSubscription,
    EventSubscriptionOrigin,
    TimerEverySource,
    UpdateEventSubscription,
)
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelPreparationBinding,
    PreparedEffect,
    kernel_op,
)
from perdura.abi.plugin.module_reference import PluginCallableReference
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.module_documentation import ModuleDocs
from perdura.abi.tool.specification import (
    CallableExecutionKind,
    CallableExecutionSpec,
    ModuleTier,
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.primitive.identities import OccurredAt
from pydantic import BaseModel, ConfigDict


class EveryTool(Tool):
    contract = tool_contract(
        name="every",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"replacer_every"}),
        ),
        description="Let a timer fire at another interval.",
        signature="await replacer.every(subscription_id: str, seconds: float, action: dict | None = None) -> dict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.LOCAL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self, subscription_id: str, seconds: float, action: dict | None = None
    ) -> dict:
        return await self._ctx.sys_call(
            "replacer_every",
            {"subscription_id": subscription_id, "seconds": seconds, "action": action},
        )


class Request(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    subscription_id: str
    seconds: float
    action: dict | None = None


async def _replace(request: Request, context) -> dict:
    # The sandbox imports this module too, without the Host's own packages.
    from perdura.kernel.messaging.command import Command
    from perdura.kernel.messaging.idempotency import derive_message_id

    operations = context.run_owned_operations
    command_id = operations.command_id("replace")
    event_message_id = derive_message_id(command_id, 0)
    async with operations.coordinator.hold():
        await operations.submit(
            Command(
                command_id=command_id,
                name=UPDATE_EVENT_SUBSCRIPTION,
                data=UpdateEventSubscription(
                    subscription=EventSubscription.model_validate(
                        {
                            "subscription_id": request.subscription_id,
                            "owner_context_id": context.context_id,
                            "filesystem_source": None,
                            "action": request.action,
                            "origin": EventSubscriptionOrigin.AGENT,
                            "source": TimerEverySource(
                                seconds=request.seconds, max_fires=5
                            ),
                        }
                    ),
                    event_message_id=event_message_id,
                    cancel_schedule_message_id=derive_message_id(command_id, 1),
                    register_schedule_message_id=derive_message_id(command_id, 2),
                    occurred_at=OccurredAt(time.time()),
                ),
            )
        )
    return {"replaced": request.subscription_id}


class Provider:
    @classmethod
    def operation_declarations(cls):
        return (
            kernel_op(
                "replacer_every",
                KernelMethodBinding(cls._unprepared, "every", owner_type=cls),
                prepare=KernelPreparationBinding(
                    KernelMethodBinding(cls._prepare, "every", owner_type=cls),
                    owner_type=cls,
                ),
                ceiling=SyscallCeiling.LOCAL,
            ),
        )

    def ops(self):
        return tuple(item.bind_to(self) for item in self.operation_declarations())

    async def _unprepared(self, selector, arguments, context):
        raise RuntimeError("replacer_every runs only as a prepared operation")

    async def _prepare(self, selector, arguments, context):
        needed = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=context.instance_id, context_id=context.context_id
            ),
            level=PermissionLevel.READ_WRITE,
        )
        return PreparedEffect(
            provider_input=Request.model_validate(arguments),
            _execute=_replace,
            requirements=(needed,),
            ownership=(needed,),
        )

    async def shutdown(self) -> None:
        return None


def build(ctx) -> Provider:
    return Provider()


def register(ctx) -> None:
    ctx.declare_tool_surface(
        PluginToolSurfaceDeclaration(
            module="replacer",
            tools=(EveryTool,),
            module_docs=(
                PluginModuleDocsDeclaration(
                    module_name="replacer",
                    docs=ModuleDocs(prompt_summary="Changes the interval of a timer."),
                    tier=ModuleTier.STANDARD,
                ),
            ),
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
