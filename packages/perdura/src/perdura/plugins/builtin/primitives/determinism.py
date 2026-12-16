"""Host-authoritative entropy kernel op.

``entropy.bytes`` is the DET-1 determinism syscall: the kernel reads host
entropy here (outside the sandbox), and the dispatch pipeline records the result
so matching repeated operations reuse it without re-executing. It carries no
plugin state, so it is owned by the primitives runtime backing via a dedicated
determinism ops driver.
"""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.entropy import EntropyRequest
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.permission import (
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)


class DeterminismKernelOps:
    """Ops driver exposing the host-authoritative entropy syscall."""

    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return (
            kernel_op(
                "entropy.bytes",
                cls._prepare_entropy,
                prepare=KernelPreparationBinding(cls._prepare_entropy, owner_type=cls),
                ceiling=SyscallCeiling.LOCAL,
            ),
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def _prepare_entropy(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        intent = EntropyRequest.model_validate(arguments)
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind="entropy",
                resource_identity=str(ctx.context_id),
            ),
            level=PermissionLevel.READ,
        )
        return PreparedEffect(
            provider_input=intent,
            _execute=self._run_entropy,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def _run_entropy(
        self, intent: EntropyRequest, _ctx: StepKernelCtx
    ) -> JsonObject:
        return intent.host_result()

    async def shutdown(self) -> None:
        return None


__all__ = ["DeterminismKernelOps"]
