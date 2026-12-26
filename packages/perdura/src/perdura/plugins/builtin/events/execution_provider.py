"""Event syscalls, prepared and carried out by the Host."""

from collections.abc import Sequence

from perdura.abi.execution.event_operations import parse_event_request
from perdura.abi.execution.run_owned_operations import (
    EventOperation,
    HostOperation,
    HostOperationRequest,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.plugins.tool.host_operation_provider import HostOperationProvider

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


class EventExecutionProvider(HostOperationProvider):
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(
            cls.declared(
                operation,
                module="events.webhook" if operation in _WEBHOOK_OPERATIONS else None,
                ceiling=(
                    SyscallCeiling.SETTLE
                    if operation in _WEBHOOK_SETTLE_OPERATIONS
                    else SyscallCeiling.LOCAL
                ),
            )
            for operation in EventOperation
        )

    def request(
        self, operation: HostOperation, arguments: JsonObject
    ) -> HostOperationRequest:
        return parse_event_request(EventOperation(operation), arguments)


__all__ = ["EventExecutionProvider"]
