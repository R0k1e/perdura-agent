"""Declare the operations the Host carries out itself."""

from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import (
    HostOperation,
    HostOperationRequest,
    require_run_owned_operations,
)
from perdura.abi.execution.scope_write import ScopeArgument
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffectPort,
    kernel_op,
)


class HostOperationProvider:
    """A Plugin's operations that one entry of the Host prepares."""

    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        raise NotImplementedError

    @classmethod
    def declared(
        cls,
        operation: HostOperation,
        *,
        ceiling: SyscallCeiling = SyscallCeiling.LOCAL,
        module: str | None = None,
        scope_argument: ScopeArgument | None = None,
    ) -> KernelOperationRegistration:
        prepare = KernelMethodBinding(cls._prepare, operation, owner_type=cls)
        return kernel_op(
            operation.value,
            prepare,
            prepare=KernelPreparationBinding(prepare, owner_type=cls),
            module=module,
            ceiling=ceiling,
            scope_argument=scope_argument,
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    def request(
        self, operation: HostOperation, arguments: JsonObject
    ) -> HostOperationRequest:
        """The arguments of a call, refused here when the operation cannot take them."""

        return arguments

    async def _prepare(
        self, operation: HostOperation, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        return await require_run_owned_operations(context).prepare_host_operation(
            operation, self.request(operation, arguments), context
        )


__all__ = ["HostOperationProvider"]
