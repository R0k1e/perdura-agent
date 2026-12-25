"""Plugin lifecycle kernel-call provider over the task-owned capability."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.plugin_operations import validate_plugin_request
from perdura.abi.execution.run_owned_operations import (
    PluginOperation,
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
from perdura.plugins.builtin.plugin.plugin_tools import (
    INSTANCE_PLUGIN_TOOL_MODULE,
    PLUGIN_DEV_TOOL_MODULE,
    PLUGIN_TOOL_MODULE,
)

# A catalog search and a remote install reach a service the runtime does not
# own. Every other operation reads and writes local package trees, whose length
# follows the machine's load and the package's size, so no wall clock ends it.
_CEILINGS: dict[PluginOperation, SyscallCeiling] = {
    PluginOperation.SEARCH: SyscallCeiling.EXTERNAL,
    PluginOperation.PREPARE_REMOTE_INSTALL: SyscallCeiling.EXTERNAL,
    PluginOperation.INSTALL_REMOTE: SyscallCeiling.EXTERNAL,
}


class PluginExecutionProvider:
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(
            kernel_op(
                operation.value,
                KernelMethodBinding(cls._prepare, operation, owner_type=cls),
                prepare=KernelPreparationBinding(
                    KernelMethodBinding(cls._prepare, operation, owner_type=cls),
                    owner_type=cls,
                ),
                module=_module_for(operation),
                ceiling=_CEILINGS.get(operation, SyscallCeiling.LOCAL),
            )
            for operation in PluginOperation
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _prepare(
        self,
        operation: PluginOperation,
        arguments: JsonObject,
        context: StepKernelCtx,
    ) -> PreparedEffectPort:
        request = validate_plugin_request(operation, arguments)
        return await require_run_owned_operations(context).prepare_plugin(
            operation, request, context
        )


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
