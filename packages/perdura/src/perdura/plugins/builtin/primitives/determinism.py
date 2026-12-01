"""Host-authoritative entropy kernel op.

``entropy.bytes`` is the DET-1 determinism syscall: the kernel reads host
entropy here (outside the sandbox), and the dispatch pipeline records the result
so matching repeated operations reuse it without re-executing. It carries no
plugin state, so it is owned by the primitives runtime backing via a dedicated
determinism ops driver.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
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
from pydantic import BaseModel, ConfigDict, Field

# Upper bound on a single ``entropy.bytes`` request. Callers only ever request
# a per-step pool refill (SecurityConfig.entropy_pool_bytes, default 4096); this
# cap is a hard ceiling against a misconfigured/hostile request, not a tuning knob.
_ENTROPY_BYTES_MAX = 1_048_576


class EntropyRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    n: int = Field(strict=True, gt=0, le=_ENTROPY_BYTES_MAX)


async def _op_entropy_bytes(
    args: JsonObject,
    _ctx: StepKernelCtx,
) -> JsonObject:
    """Kernel-side entropy source for the sandbox's ``entropy.bytes`` syscall.

    Runs unsandboxed (this is the host process, not the seccomp/bwrap-confined
    sandbox subprocess) so it is the only place inside the syscall path allowed
    to read real host entropy. The dispatcher records this result and serves
    the recorded bytes for a matching repeated OperationId
    without re-executing this function — see syscall_bus._syscall.
    """
    intent = EntropyRequest.model_validate(args)
    raw = os.urandom(intent.n)
    return {"data_b64": base64.b64encode(raw).decode("ascii")}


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
        self, intent: EntropyRequest, ctx: StepKernelCtx
    ) -> JsonObject:
        return await _op_entropy_bytes(intent.model_dump(mode="json"), ctx)

    async def shutdown(self) -> None:
        return None


__all__ = ["DeterminismKernelOps"]
