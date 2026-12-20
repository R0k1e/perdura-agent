"""Sandbox calls retain the Host's canonical permission refusal over the wire.

A context effect is inside the sandbox, so a stored rule does not stop it.
A network leaving with approval never is refused before the effect runs, and
that refusal is the policy failure the sandbox process sees.
"""

import asyncio
import json
from queue import SimpleQueue
from time import time

import pytest
from anyio import create_task_group, to_thread
from helpers.native_run_operation_boundary import (
    NativeProviderContext,
    NativeRunOperationBoundary,
)
from perdura.abi.execution.context import StepKernelCtx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.sandbox_policy import ApprovalPolicy
from perdura.abi.execution.syscall import (
    OperationFailed,
    RecordedSyscallFailure,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallErrorCategory,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.host_ports import PreparedEffect, kernel_op
from perdura.abi.plugin.ownership import OwnerScopeKind
from perdura.abi.plugin.permission import (
    ContextPermissionObject,
    NetworkEndpointPermissionObject,
    NetworkNamespace,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.infra.runtime.sandbox import process_ipc
from perdura.infra.runtime.sandbox.process import SandboxProcess
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.kernel.actor.state import LOCAL_INSTANCE_ID
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import OccurredAt, StepId
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class EffectInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


def _apply_settings(boundary: NativeRunOperationBoundary, **values: object) -> None:
    state = boundary.state
    run = state.runs[-1]
    boundary.state = state.with_execution(
        run.model_copy(
            update={
                "configuration": run.configuration.model_copy(
                    update={
                        "settings": run.configuration.settings.model_copy(update=values)
                    }
                )
            }
        )
    )


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ("allowed", "denied"))
async def test_host_object_policy_controls_the_real_sandbox_syscall_transport(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    boundary = NativeRunOperationBoundary(tmp_path)
    owner = boundary.state.record.context_id
    if mode == "allowed":
        requirement = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=owner
            ),
            level=PermissionLevel.READ_WRITE,
        )
    else:
        _apply_settings(boundary, network=False, approval=ApprovalPolicy.NEVER)
        requirement = PermissionRequirement(
            object=NetworkEndpointPermissionObject(
                instance_id=LOCAL_INSTANCE_ID,
                namespace=NetworkNamespace.TASK,
                host="api.example.test",
                port=443,
            ),
            level=PermissionLevel.READ,
        )
    effects: list[str] = []

    async def unprepared(arguments: JsonObject, context: StepKernelCtx):
        raise RuntimeError("The provider requires preparation")

    async def execute(command: EffectInput, context: StepKernelCtx):
        effects.append("committed effect")
        return {"answer": 42}

    async def prepare(arguments: JsonObject, context: StepKernelCtx):
        return PreparedEffect(
            provider_input=EffectInput(), _execute=execute, requirements=(requirement,)
        )

    dispatcher = VFSDispatcher()
    dispatcher.register_kernel_op(
        kernel_op("fixture.effect", unprepared, prepare=prepare),
        owner=(OwnerScopeKind.CONTEXT, str(owner)),
    )

    class Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            arguments = _JSON_OBJECT.validate_python(request.arguments)
            native = boundary.executor(
                str(request.name), arguments, operation_id=request.operation_id
            )
            try:
                result = await dispatcher.dispatch(
                    native.snapshot().operations.require(native.operation_id).request,
                    NativeProviderContext(native),
                )
                outcome = RecordedSyscallSuccess(result=result)
            except Exception as failure:
                error = permission_failure(failure, operation_id=request.operation_id)
                if error is None:
                    raise
                outcome = RecordedSyscallFailure(error=error)
            return SandboxSyscallReply(
                operation_id=request.operation_id, outcome=outcome
            )

        async def record_resolved_writes(
            self,
            *,
            step_id: StepId,
            deadline_at: OccurredAt,
            writes: tuple[CapturedFileWrite, ...],
        ) -> None:
            return None

    class TransportPeer:
        project_syscall_reply = SandboxProcess.project_syscall_reply

        def __init__(self):
            self._runtime_identity = "fixture-runtime"
            self._context_id = owner
            self._run_id = boundary.template.run_id
            self._pending_operation_ids = set()
            self._abandoned_waits = {}
            self._code_run_ends = {}
            self._code_run_submissions = {}
            self._on_syscall = Handler()

    process = TransportPeer()
    sandbox = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=owner,
        run_id=boundary.template.run_id,
        runtime_identity="fixture-runtime",
    )
    sandbox.current_step_id = boundary.template.step_id
    sandbox.current_deadline_at = (
        time()
        + boundary.template.deadline_factory().remaining_seconds(
            asyncio.get_running_loop().time()
        )
    )
    queue: SimpleQueue[list[bytes] | None] = SimpleQueue()
    sandbox.write_queue = queue

    async def receive_reply(
        _process: object, message: dict[str, object], *, deadline: LocalDeadline
    ) -> None:
        reply = SandboxSyscallReply.model_validate(
            {"operation_id": message["operation_id"], "outcome": message["outcome"]}
        )
        sandbox.pending_syscalls[str(reply.operation_id)].set_result(message)

    monkeypatch.setattr(process_ipc, "send", receive_reply)

    async def host_transport() -> None:
        frames = await to_thread.run_sync(queue.get)
        if frames is None:
            raise ValueError("Sandbox transport ended before its call")
        request = _JSON_OBJECT.validate_python(json.loads(frames[1]))
        await process_ipc.handle_syscall(process, request)

    async with create_task_group() as tasks:
        tasks.start_soon(host_transport)
        bus = SandboxCtxBus(sandbox)
        if mode == "denied":
            with pytest.raises(OperationFailed) as refused:
                await bus.sys_call("fixture.effect", {})
            assert refused.value.error.category is SyscallErrorCategory.POLICY
            assert effects == []
        else:
            assert await bus.sys_call("fixture.effect", {}) == {"answer": 42}
            assert effects == ["committed effect"]
