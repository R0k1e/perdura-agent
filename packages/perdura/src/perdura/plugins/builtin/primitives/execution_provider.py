"""Task-bound primitive execution providers."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.context import (
    StepKernelCtx,
)
from perdura.abi.execution.run_owned_operations import (
    InteractionOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.scope_write import (
    ScopeArgument,
    ScopeJudgement,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffectPort,
    kernel_op,
)

_MODELS_FIELD = "models"

# The scope a secret request carries is where the caller proposes the answer
# be placed; the person answering decides it.
_INTERACTION_SCOPE_ARGUMENTS: dict[InteractionOperation, ScopeArgument] = {
    InteractionOperation.COLLECT_SECRET: ScopeArgument(
        judged=ScopeJudgement.PROPOSAL, tool="request_secret"
    ),
}


class PrimitiveExecutionProvider:
    """Provide primitive ops using only committed Step capabilities."""

    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return (
            *tuple(
                kernel_op(
                    operation.value,
                    cls._prepare_interaction,
                    prepare=KernelPreparationBinding(
                        cls._prepare_interaction, owner_type=cls
                    ),
                    scope_argument=_INTERACTION_SCOPE_ARGUMENTS.get(operation),
                    ceiling=SyscallCeiling.LOCAL,
                )
                for operation in InteractionOperation
            ),
            *tuple(
                kernel_op(
                    operation.value,
                    cls._prepare_channel,
                    prepare=KernelPreparationBinding(
                        cls._prepare_channel, owner_type=cls
                    ),
                    module=IM_MODULE_ROOT
                    if operation
                    in {
                        ChannelOperation.ATTACH_IM_SESSION,
                        ChannelOperation.DETACH_IM_SESSION,
                    }
                    else "communication",
                    ceiling=SyscallCeiling.LOCAL,
                )
                for operation in ChannelOperation
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _prepare_interaction(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await require_run_owned_operations(ctx).prepare_interaction(
            InteractionOperation(str(ctx.request.name)), arguments, ctx
        )

    async def _prepare_channel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await require_run_owned_operations(ctx).prepare_channel(
            ChannelOperation(str(ctx.request.name)), arguments, ctx
        )
