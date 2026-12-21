"""Generic async Handle result reads belong to the runtime primitives."""

from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import (
    OperationOperation,
    RunOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffectPort,
    kernel_op,
)


class OperationExecutionProvider:
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return (
            kernel_op(
                RunOperation.CANONICAL_CODE.value,
                cls._run,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
                ceiling=SyscallCeiling.LOCAL,
            ),
            *(
                kernel_op(
                    operation.value,
                    KernelMethodBinding(cls._operation, operation, owner_type=cls),
                    prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
                    # A five-second Handle settle needs a ceiling above SETTLE's
                    # equal five-second limit, including boundary overhead.
                    ceiling=(
                        SyscallCeiling.LOCAL
                        if operation is OperationOperation.STATE_READ
                        else SyscallCeiling.EXTERNAL
                    ),
                )
                for operation in OperationOperation
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _operation(
        self,
        operation: OperationOperation,
        arguments: dict[str, object],
        context: StepKernelCtx,
    ) -> object:
        raise RuntimeError("Operation reads execute only their prepared effect")

    async def _run(
        self, arguments: dict[str, object], context: StepKernelCtx
    ) -> object:
        raise RuntimeError("Canonical source reads execute only their prepared effect")

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        name = str(context.request.name)
        operation = (
            RunOperation.CANONICAL_CODE
            if name == RunOperation.CANONICAL_CODE.value
            else OperationOperation(name)
        )
        return await require_run_owned_operations(context).prepare_operation(
            operation, arguments, context
        )
