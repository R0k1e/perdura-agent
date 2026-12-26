"""Interaction and Channel syscalls, prepared and carried out by the Host."""

from collections.abc import Sequence

from perdura.abi.execution.run_owned_operations import InteractionOperation
from perdura.abi.execution.scope_write import (
    ScopeArgument,
    ScopeJudgement,
)
from perdura.abi.plugin.channel import ChannelOperation
from perdura.abi.plugin.gateway_setup_calls import IM_MODULE_ROOT
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.plugins.tool.host_operation_provider import HostOperationProvider

# The scope a secret request carries is where the caller proposes the answer
# be placed; the person answering decides it.
_INTERACTION_SCOPE_ARGUMENTS: dict[InteractionOperation, ScopeArgument] = {
    InteractionOperation.COLLECT_SECRET: ScopeArgument(
        judged=ScopeJudgement.PROPOSAL, tool="request_secret"
    ),
}


class PrimitiveExecutionProvider(HostOperationProvider):
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return (
            *(
                cls.declared(
                    operation,
                    scope_argument=_INTERACTION_SCOPE_ARGUMENTS.get(operation),
                )
                for operation in InteractionOperation
            ),
            *(
                cls.declared(
                    operation,
                    module=IM_MODULE_ROOT
                    if operation
                    in {
                        ChannelOperation.ATTACH_IM_SESSION,
                        ChannelOperation.DETACH_IM_SESSION,
                    }
                    else "communication",
                )
                for operation in ChannelOperation
            ),
        )
