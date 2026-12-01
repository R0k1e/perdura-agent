"""Event kernel-call provider over one task-owned capability."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.event_operations import parse_event_request
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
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

_WEBHOOK_OPERATIONS = frozenset(
    {
        EventOperation.WEBHOOK_REGISTER,
        EventOperation.WEBHOOK_LIST,
        EventOperation.WEBHOOK_REMOVE,
    }
)
_WEBHOOK_SETTLE_OPERATIONS = frozenset(
    {
        EventOperation.WEBHOOK_REGISTER,
        EventOperation.WEBHOOK_REMOVE,
    }
)


class EventExecutionProvider:
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(
            kernel_op(
                operation.value,
                KernelMethodBinding(cls._event, operation, owner_type=cls),
                module="events.webhook" if operation in _WEBHOOK_OPERATIONS else None,
                prepare=KernelPreparationBinding(cls._prepare, owner_type=cls),
                ceiling=(
                    SyscallCeiling.SETTLE
                    if operation in _WEBHOOK_SETTLE_OPERATIONS
                    else SyscallCeiling.LOCAL
                ),
            )
            for operation in EventOperation
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _event(
        self,
        operation: EventOperation,
        arguments: dict[str, object],
        context: StepKernelCtx,
    ) -> object:
        raise RuntimeError("Event operations execute only their prepared effect")

    async def _prepare(
        self, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        operation = EventOperation(str(context.request.name))
        return await require_run_owned_operations(context).prepare_event(
            operation,
            parse_event_request(operation, arguments),
            context,
        )


__all__ = ["EventExecutionProvider"]
