"""Skill syscalls, prepared and carried out by the Host."""

from collections.abc import Sequence

from perdura.abi.execution.run_owned_operations import SkillOperation
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.plugins.tool.host_operation_provider import HostOperationProvider


class SkillExecutionProvider(HostOperationProvider):
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(cls.declared(operation) for operation in SkillOperation)


__all__ = ["SkillExecutionProvider"]
