"""Plugin syscalls, prepared and carried out by the Host."""

from collections.abc import Sequence

from perdura.abi.execution.plugin_operations import validate_plugin_request
from perdura.abi.execution.run_owned_operations import (
    HostOperation,
    HostOperationRequest,
    PluginOperation,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import KernelOperationRegistration
from perdura.plugins.builtin.plugin.plugin_tools import (
    INSTANCE_PLUGIN_TOOL_MODULE,
    PLUGIN_DEV_TOOL_MODULE,
    PLUGIN_TOOL_MODULE,
)
from perdura.plugins.tool.host_operation_provider import HostOperationProvider

# A catalog search and a remote install reach a service the runtime does not
# own. Every other operation reads and writes local package trees, whose length
# follows the machine's load and the package's size, so no wall clock ends it.
_CEILINGS: dict[PluginOperation, SyscallCeiling] = {
    PluginOperation.SEARCH: SyscallCeiling.EXTERNAL,
    PluginOperation.PREPARE_REMOTE_INSTALL: SyscallCeiling.EXTERNAL,
    PluginOperation.INSTALL_REMOTE: SyscallCeiling.EXTERNAL,
}


class PluginExecutionProvider(HostOperationProvider):
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(
            cls.declared(
                operation,
                module=_module_for(operation),
                ceiling=_CEILINGS.get(operation, SyscallCeiling.LOCAL),
            )
            for operation in PluginOperation
        )

    def request(
        self, operation: HostOperation, arguments: JsonObject
    ) -> HostOperationRequest:
        return validate_plugin_request(PluginOperation(operation), arguments)


# The authoring operations are reached under their own module, so a permission
# scoped to it names them and nothing else.
_DEV_OPERATIONS = frozenset(
    {PluginOperation.NEW, PluginOperation.PACK, PluginOperation.CHECKOUT}
)


def _module_for(operation: PluginOperation) -> str:
    if operation is PluginOperation.REMOVE:
        return INSTANCE_PLUGIN_TOOL_MODULE
    return (
        PLUGIN_DEV_TOOL_MODULE if operation in _DEV_OPERATIONS else PLUGIN_TOOL_MODULE
    )


__all__ = ["PluginExecutionProvider"]
