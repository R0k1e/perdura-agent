"""Sandbox calls retain the Host's canonical permission refusal over the wire.

A context effect is inside the sandbox, so a stored rule does not stop it.
A network leaving with approval never is refused before the effect runs, and
that refusal is the policy failure the sandbox process sees.
"""

from queue import SimpleQueue

import pytest
from anyio import Lock, create_task_group, to_thread
from helpers.code_call_operations import (
    CodeCallProviderContext,
    open_code_call_context,
)
from helpers.sandbox_channel import sent_message
from helpers.web_request_execution import _WebBuiltinMaterializer
from perdura.abi.execution.context import ExecutionSettings, StepKernelCtx
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.permission_failure import permission_failure
from perdura.abi.execution.sandbox_policy import ApprovalPolicy, HostSecurity
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.abi.execution.syscall import (
    OperationFailed,
    OperationPhase,
    RecordedSyscallFailure,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallErrorCategory,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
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
from perdura.app.context_live_permissions import ContextLivePermissions
from perdura.app.context_runtime_queries import ContextRuntimeQueries
from perdura.infra.runtime.sandbox import process_ipc
from perdura.infra.runtime.sandbox.process import SandboxProcess
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.kernel.instance.rows import LOCAL_INSTANCE_ID
from perdura.kernel.vfs.dispatcher import VFSDispatcher
from perdura.primitive.identities import OccurredAt, StepId
from pydantic import BaseModel, ConfigDict, TypeAdapter

_JSON_OBJECT = TypeAdapter(JsonObject)


class EffectInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ("allowed", "denied"))
async def test_host_object_policy_controls_the_real_sandbox_syscall_transport(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    context = await open_code_call_context(tmp_path)
    owner = context.context_id
    security = HostSecurity()
    if mode == "allowed":
        requirement = PermissionRequirement(
            object=ContextPermissionObject(
                instance_id=LOCAL_INSTANCE_ID, context_id=owner
            ),
            level=PermissionLevel.READ_WRITE,
        )
    else:
        security = HostSecurity(network=False, approval=ApprovalPolicy.NEVER)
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
        kernel_op(
            "fixture.effect",
            unprepared,
            prepare=prepare,
            ceiling=SyscallCeiling.INLINE,
        ),
        owner=(OwnerScopeKind.CONTEXT, str(owner)),
    )

    queries = ContextRuntimeQueries(
        context,
        coordinator=context.coordinator,
        defaults=ExecutionSettings(),
        materializer=_WebBuiltinMaterializer(),
        security=security,
    )

    class Handler:
        async def __call__(self, request: SandboxSyscallRequest) -> SandboxSyscallReply:
            arguments = _JSON_OBJECT.validate_python(request.arguments)
            call = await context.records_call(
                str(request.name), arguments, phase=OperationPhase.EXECUTING
            )
            native = context.executor(
                call,
                services={
                    "configurations": queries,
                    "live_permissions": ContextLivePermissions(owner, queries),
                },
            )
            try:
                result = await dispatcher.dispatch(
                    call.request, CodeCallProviderContext(native, call.request)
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
            self._run_id = None
            self._pending_operation_ids = set()
            self._abandoned_waits = {}
            self._code_run_ends = {}
            self._value_reply = Lock()
            step = "code-step"
            self._code_run_submissions = {
                step: SandboxSubmission(
                    kind=SandboxSubmissionKind.CODE_RESOURCE,
                    token=SubmissionToken(step),
                    ordinal=0,
                )
            }
            self._on_syscall = Handler()
            self._call_place = None

    process = TransportPeer()
    sandbox = SandboxProcessContext(
        patch={},
        workdir=str(tmp_path),
        context_id=owner,
        run_id=None,
        runtime_identity="fixture-runtime",
    )
    sandbox.current_step_id = StepId("code-step")
    queue: SimpleQueue[list[bytes | memoryview]] = SimpleQueue()
    sandbox.channel_writer = queue

    async def receive_reply(_process: object, message: dict[str, object]) -> None:
        reply = SandboxSyscallReply.model_validate(
            {"operation_id": message["operation_id"], "outcome": message["outcome"]}
        )
        sandbox.pending_syscalls[str(reply.operation_id)].set_result(message)

    monkeypatch.setattr(process_ipc, "send", receive_reply)

    async def host_transport() -> None:
        payload = await to_thread.run_sync(queue.get)
        request = _JSON_OBJECT.validate_python(sent_message(payload))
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
    await context.held.close()
