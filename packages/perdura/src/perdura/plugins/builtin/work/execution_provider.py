"""Work syscalls through the unique Run-owned operation port."""

from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import (
    WorkOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.work_operations import parse_work_request
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffectPort,
    kernel_op,
)


class WorkExecutionProvider:
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(
            kernel_op(
                operation.value,
                KernelMethodBinding(cls._work, operation, owner_type=cls),
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
                ceiling=SyscallCeiling.LOCAL,
            )
            for operation in WorkOperation
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _work(
        self,
        operation: WorkOperation,
        arguments: dict[str, object],
        context: StepKernelCtx,
    ) -> object:
        raise RuntimeError("Work operations execute only their prepared effect")

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        operation = WorkOperation(str(context.request.name))
        return await require_run_owned_operations(context).prepare_work(
            operation,
            parse_work_request(operation, arguments),
            context,
        )
