"""Task Skill kernel-call provider."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.run_owned_operations import (
    SkillOperation,
    require_run_owned_operations,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.json import JsonObject, JsonValue
from perdura.abi.plugin.host_ports import (
    KernelMethodBinding,
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class PreparedSkillCall(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    operation: SkillOperation
    arguments: JsonObject
    context_id: ContextId
    run_id: RunId
    step_id: StepId
    operation_id: OperationId


class SkillExecutionProvider:
    @classmethod
    def operation_declarations(cls) -> Sequence[KernelOperationRegistration]:
        return tuple(
            kernel_op(
                operation.value,
                KernelMethodBinding(cls._unprepared, operation, owner_type=cls),
                prepare=KernelPreparationBinding(
                    KernelMethodBinding(cls._prepare, operation, owner_type=cls),
                    owner_type=cls,
                ),
                ceiling=SyscallCeiling.LOCAL,
            )
            for operation in SkillOperation
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def shutdown(self) -> None:
        return None

    async def _unprepared(
        self,
        operation: SkillOperation,
        arguments: dict[str, object],
        context: StepKernelCtx,
    ) -> object:
        raise RuntimeError("Skill operations execute only a prepared effect")

    async def _prepare(
        self, operation: SkillOperation, arguments: JsonObject, context: StepKernelCtx
    ) -> PreparedEffectPort:
        requirement = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=context.instance_id, context_id=context.context_id
            ),
            level=PermissionLevel.READ
            if operation is SkillOperation.LIST
            else PermissionLevel.READ_WRITE,
        )
        command = PreparedSkillCall(
            operation=operation,
            arguments=_JSON_OBJECT.validate_python(arguments),
            context_id=context.context_id,
            run_id=context.run_id,
            step_id=context.step_id,
            operation_id=context.operation_id,
        )
        return PreparedEffect(
            provider_input=command,
            _execute=self._execute,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def _execute(
        self, command: PreparedSkillCall, context: StepKernelCtx
    ) -> JsonValue:
        if (
            command.context_id,
            command.run_id,
            command.step_id,
            command.operation_id,
        ) != (
            context.context_id,
            context.run_id,
            context.step_id,
            context.operation_id,
        ):
            raise PermissionError("Prepared Skill call belongs to another source")
        return await require_run_owned_operations(context).skill(
            command.operation, command.arguments
        )


__all__ = ["SkillExecutionProvider"]
