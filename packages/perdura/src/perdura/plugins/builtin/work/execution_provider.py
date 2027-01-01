"""Work syscalls, prepared and carried out by the Host."""

from collections.abc import Sequence

from perdura.abi.execution.run_owned_operations import (
    HostOperation,
    HostOperationRequest,
    WorkOperation,
)
from perdura.abi.execution.work_operations import parse_work_request
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.plugins.tool.host_operation_provider import HostOperationProvider


class WorkExecutionProvider(HostOperationProvider):
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(cls.declared(operation) for operation in WorkOperation)

    def request(
        self, operation: HostOperation, arguments: JsonObject
    ) -> HostOperationRequest:
        return parse_work_request(WorkOperation(operation), arguments)
