"""Reads of recorded code and of an Operation, and the end of a waiting one."""

from collections.abc import Sequence

from perdura.abi.execution.operation_names import OperationOperation
from perdura.abi.execution.run_owned_operations import (
    RunOperation,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.plugins.tool.host_operation_provider import HostOperationProvider


class OperationExecutionProvider(HostOperationProvider):
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return (
            cls.declared(RunOperation.CANONICAL_CODE),
            # Reading a result waits for the Operation as long as its argument
            # says; `await handle` says until it ends.
            cls.declared(OperationOperation.RESULT_READ, ceiling=SyscallCeiling.STEP),
            cls.declared(OperationOperation.STATE_READ),
            cls.declared(OperationOperation.CANCEL),
        )
