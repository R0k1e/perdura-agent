"""End-to-end: a syscall failure reaches Agent code as a type it can branch on.

Real Agent source runs through the real ``exec_step_flow`` against a real
Run sandbox namespace; its tool call crosses the real syscall bus as JSON,
is answered by the real ``RecordedSandboxSyscallDispatcher`` through the real
``process_ipc`` boundary, and is decoded by the real sandbox reply path. Nothing
between the Agent's ``except`` clause and the Kernel's committed outcome is
stubbed except the effect itself and the ZMQ transport, which are the two true
external edges.

The decision under test is the one a retry depends on: a recorded failure proves
the external effect did not apply, while an unknown outcome leaves it possibly
applied, so the two must not be reachable through the same ``except`` clause.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any

import pytest
from helpers.host_environment import real_host_execution_snapshot
from helpers.process_boundary import SHARED_LOOPBACK_BOUNDARY
from helpers.python_values import InMemoryPythonValueRepository
from helpers.sandbox_run_admission import NoTaskNetworkEffects
from perdura.abi.execution.current_context import get_sandbox_ctx, set_sandbox_ctx
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.sandbox import ISandboxCtx, SandboxProfile
from perdura.abi.execution.sandbox_submission import SandboxSubmissionKind
from perdura.abi.execution.syscall import (
    OperationOrigin,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallRequest,
    SyscallResult,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.json import JsonValue
from perdura.abi.notice.message import Message, MessageAuthority
from perdura.abi.tool.availability import AgentRole
from perdura.abi.tool.definition import Tool, tool_contract
from perdura.abi.tool.specification import (
    ToolCallKind,
    ToolGist,
    ToolReturnKind,
    ToolTier,
)
from perdura.app.plugin_host.hooks import RuntimeHookRegistry
from perdura.infra.runtime.execution.python_value_syscall import (
    IdentitySandboxSyscallArgumentNormalizer,
)
from perdura.infra.runtime.execution.recorded_syscall_dispatcher import (
    RecordedSandboxSyscallDispatcher,
    step_operation_origin,
)
from perdura.infra.runtime.sandbox import process_ipc
from perdura.infra.runtime.sandbox.bootstrap import (
    TaskExecutionNamespace,
    build_system_namespace,
)
from perdura.infra.runtime.sandbox.bootstrap_builtins import Module
from perdura.infra.runtime.sandbox.exec_flow import ToolMaps, exec_step_flow
from perdura.infra.runtime.sandbox.patches import resolve_compute_ceilings
from perdura.infra.runtime.sandbox.process import SandboxLaunchConfig, SandboxProcess
from perdura.infra.runtime.sandbox.process_env import build_patch_config
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.infra.runtime.sandbox.syscall_bus import SandboxCtxBus
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.models import ContextRecord
from perdura.kernel.context.permissions import GoalApprovalGrants
from perdura.kernel.context.state import ContextState
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import AttemptOrdinal
from perdura.kernel.messaging.command import Command
from perdura.kernel.messaging.message_log import AppendReceipt
from perdura.kernel.run.projections import StepProjection
from perdura.kernel.syscall.commands import (
    RECORD_SYSCALL_EXECUTION_STARTED,
    RECORD_SYSCALL_FAILURE,
    RECORD_SYSCALL_OUTCOME_UNKNOWN,
    RECORD_SYSCALL_REQUEST,
    RECORD_SYSCALL_SUCCESS,
    RecordSyscallExecutionStarted,
    RecordSyscallFailure,
    RecordSyscallOutcomeUnknown,
    RecordSyscallRequest,
    RecordSyscallSuccess,
    decide_record_execution_started,
    decide_record_failure,
    decide_record_outcome_unknown,
    decide_record_request,
    decide_record_success,
)
from perdura.kernel.syscall.messages import reduce_syscall_message
from perdura.primitive.identities import (
    ContextId,
    LogPosition,
    MessageId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import FIRST_SANDBOX_OPERATION_ORDINAL

_CONTEXT_ID = ContextId("context-typed-failure")
_RUN_ID = RunId("run-typed-failure")
_RUNTIME_IDENTITY = str(_RUN_ID)
_STEP_ID = StepId("step-typed-failure")
_SYSCALL_NAME = "probe.effect"

type WireMessage = dict[str, Any]

_DECISION_PROGRAM = """
try:
    outcome = await probe.apply()
    decision = {"branch": "no_failure_raised"}
except OperationOutcomeUnknown as failure:
    decision = {
        "branch": "verify_before_retry",
        "code": failure.error.code,
        "category": failure.error.category.value,
    }
except OperationFailure as failure:
    decision = {
        "branch": "safe_to_retry",
        "code": failure.error.code,
        "category": failure.error.category.value,
    }
"""


class _ApplyEffect(Tool):
    """The one Agent-visible tool call in this test, and a real syscall."""

    contract = tool_contract(
        name="apply",
        description="Apply one external effect.",
        signature="probe.apply() -> dict",
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.SYSCALL,
        return_kind=ToolReturnKind.VALUE,
        gist=ToolGist.VALUE,
        result_authority=MessageAuthority.RUNTIME,
    )

    async def __call__(self) -> object:
        return await get_sandbox_ctx().sys_call(_SYSCALL_NAME, {})

    def setup(self, ctx: ISandboxCtx) -> None:
        del ctx


class _ContextAccess:
    """Fold the real syscall Commands the dispatcher submits."""

    def __init__(self) -> None:
        self.state = ContextState(
            record=ContextRecord(
                context_id=_CONTEXT_ID,
                parent_context_id=None,
                layer=AgentRole.PERSONAL,
                title="Typed syscall failures",
                goal="Expose the actual recorded outcome to Agent code",
            ),
        ).model_copy(
            update={
                "steps": (
                    StepProjection(
                        context_id=_CONTEXT_ID,
                        run_id=_RUN_ID,
                        step_id=_STEP_ID,
                        seq=StepSeq(0),
                        attempt=AttemptOrdinal(1),
                        started_message_id=MessageId("step-started-1"),
                        started_at=OccurredAt(0.5),
                        inbox_message_ids=(),
                    ),
                )
            }
        )

    def resident_state(self, context_id: ContextId) -> ContextState:
        if context_id != _CONTEXT_ID:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        return self.state

    async def submit(
        self,
        context_id: ContextId,
        command: Command,
        *,
        deadline: LocalDeadline,
    ) -> AppendReceipt:
        del deadline
        if context_id != _CONTEXT_ID:
            raise AssertionError(f"unexpected context_id={context_id!r}")
        facts = self._decide(command)
        operations = self.state.operations
        for fact in facts:
            if str(fact.meta.name).startswith("syscall."):
                operations = reduce_syscall_message(operations, fact)
        self.state = self.state.model_copy(
            update={
                "operations": operations,
                "log_position": LogPosition(int(self.state.log_position) + len(facts)),
            }
        )
        return AppendReceipt(
            first_position=LogPosition(1),
            last_position=LogPosition(len(facts)),
            message_ids=tuple(fact.meta.id for fact in facts),
        )

    def _decide(self, command: Command) -> tuple[Message, ...]:
        operations = self.state.operations
        if command.name == RECORD_SYSCALL_REQUEST:
            return decide_record_request(
                RecordSyscallRequest.model_validate(command.data),
                origin_is_active=True,
            )
        if command.name == RECORD_SYSCALL_EXECUTION_STARTED:
            return decide_record_execution_started(
                RecordSyscallExecutionStarted.model_validate(command.data),
                operations,
            )
        if command.name == RECORD_SYSCALL_SUCCESS:
            return decide_record_success(
                RecordSyscallSuccess.model_validate(command.data),
                operations,
                visible_payload=None,
            )
        if command.name == RECORD_SYSCALL_FAILURE:
            return decide_record_failure(
                RecordSyscallFailure.model_validate(command.data),
                operations,
                visible_payload=None,
            )
        if command.name == RECORD_SYSCALL_OUTCOME_UNKNOWN:
            return decide_record_outcome_unknown(
                RecordSyscallOutcomeUnknown.model_validate(command.data),
                operations,
            )
        raise AssertionError(f"unexpected command={command.name!r}")


class _ScriptedEffect:
    """The external effect edge: one scripted outcome for the Agent's tool call.

    Sandbox bootstrap syscalls are answered faithfully so the only failure the
    step can observe is the one the test scripts.
    """

    def __init__(
        self,
        *,
        outcome: RecordedSyscallOutcome | None = None,
        error: Exception | None = None,
    ) -> None:
        self._outcome = outcome
        self._error = error

    async def execute(
        self,
        request: SyscallRequest,
        *,
        operation_id: OperationId,
        origin: OperationOrigin,
        step_id: StepId,
        deadline: LocalDeadline,
        step_index: int | None = None,
    ) -> RecordedSyscallOutcome:
        del operation_id, origin, step_id, deadline, step_index
        if request.name != _SYSCALL_NAME:
            return RecordedSyscallSuccess(
                result=SyscallResult(
                    value=_bootstrap_value(request),
                )
            )
        if self._error is not None:
            raise self._error
        if self._outcome is not None:
            return self._outcome
        return RecordedSyscallSuccess(result=SyscallResult(value={"applied": True}))


def _bootstrap_value(request: SyscallRequest) -> JsonValue:
    if request.name == "entropy.bytes":
        arguments = request.arguments
        if not isinstance(arguments, dict):
            raise AssertionError(f"entropy.bytes needs arguments; got {arguments!r}")
        requested = int(str(arguments["n"]))
        return {"data_b64": base64.b64encode(bytes(requested)).decode("ascii")}
    raise AssertionError(f"unscripted bootstrap syscall name={request.name!r}")


class _HostBoundary:
    """The ZMQ edge: carry the sandbox's request into the real host boundary."""

    def __init__(self, effect: _ScriptedEffect, root: Path) -> None:
        self.messages: list[WireMessage] = []
        self.replies: list[WireMessage] = []
        self.context: SandboxProcessContext | None = None
        self.access = _ContextAccess()
        self._dispatcher = RecordedSandboxSyscallDispatcher(
            goal_grants=GoalApprovalGrants(),
            context_id=_CONTEXT_ID,
            run_id=_RUN_ID,
            access=self.access,
            executor=effect,
            argument_normalizer=IdentitySandboxSyscallArgumentNormalizer(),
            visible_tool_owner=lambda _tool_name: None,
            result_authority=lambda _tool_name: MessageAuthority.RUNTIME,
            hook_registry=RuntimeHookRegistry(),
            clock=lambda: OccurredAt(time.time()),
            origin_resolver=step_operation_origin,
            value_repository=InMemoryPythonValueRepository(),
        )

        self.process = SandboxProcess(
            SandboxLaunchConfig(
                task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                environment_root=root / "environment",
                runtime_artifacts_root=root / "runtime",
                media_inputs_root=root / "media",
                workdir=root,
                private_root=root / "private",
                security_config=SecurityConfig(),
                runtime_identity=_RUNTIME_IDENTITY,
                zmq_hub=ZMQHub(),
                host_environment=real_host_execution_snapshot(),
                context_id=_CONTEXT_ID,
                run_id=_RUN_ID,
                handle_classes=HandleClassRegistry(),
                process_boundary=SHARED_LOOPBACK_BOUNDARY,
                network_admission=NoTaskNetworkEffects(),
            )
        )
        self.process.set_syscall_handler(self._dispatcher)

    def bind(self, context: SandboxProcessContext) -> None:
        self.context = context

    def send_multipart(self, parts: list[bytes]) -> None:
        message = json.loads(parts[1].decode("utf-8"))
        self.messages.append(message)
        if message.get("type") != "syscall_request":
            return
        asyncio.get_running_loop().create_task(self._answer(message))

    async def _answer(self, request: WireMessage) -> None:
        await process_ipc.handle_syscall(self.process, request)

    def deliver(self, message: WireMessage) -> None:
        """Hand the sandbox exactly the bytes the host put on the wire."""
        context = self.context
        if context is None:
            raise RuntimeError("_HostBoundary.deliver: context is not bound")
        wire = json.loads(json.dumps(message))
        self.replies.append(wire)
        pending = context.pending_syscalls.get(str(wire["operation_id"]))
        if pending is None or pending.done():
            return
        pending.set_result(wire)

    def effect_reply(self) -> WireMessage:
        """The reply that answered the Agent's own tool call."""
        operation_ids = {
            str(message["operation_id"])
            for message in self.messages
            if message.get("name") == _SYSCALL_NAME
        }
        matched = [
            reply
            for reply in self.replies
            if str(reply["operation_id"]) in operation_ids
        ]
        if len(matched) != 1:
            raise AssertionError(f"expected one effect reply, got {len(matched)}")
        return matched[0]

    def exec_result(self) -> WireMessage:
        results = [
            message for message in self.messages if message.get("type") == "exec_result"
        ]
        if len(results) != 1:
            raise AssertionError(f"expected one exec_result, got {len(results)}")
        return results[0]


def _sandbox_runtime(
    workdir: Path,
    boundary: _HostBoundary,
) -> tuple[SandboxProcessContext, TaskExecutionNamespace]:
    workdir.mkdir(parents=True, exist_ok=True)
    patch = build_patch_config(
        workdir=workdir,
        private_root=workdir / ".perdura",
        runtime_artifacts_root=workdir / "runtime",
        environment_root=workdir / "runtime" / "environment",
        media_inputs_root=workdir / "runtime" / "media-inputs",
        security_config=SecurityConfig(),
        compute_ceilings=resolve_compute_ceilings(
            rlimit_as_mb=SecurityConfig().rlimit_as_mb,
            rlimit_cpu_seconds=SecurityConfig().rlimit_cpu_seconds,
        ),
        high_water_mark=1000,
        builtin_module_specs=(),
        top_level_tool_specs=(),
        sandbox_ctx_setter_spec=None,
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        timezone_name=None,
        tool_docs_snapshot=None,
        sandbox_profile=SandboxProfile(
            profile_id="test-sandbox",
            file_read_roots=(str(workdir.resolve()),),
            file_write_roots=(str(workdir.resolve()),),
        ),
        process_boundary_guarantees=(),
    )
    context = SandboxProcessContext(
        patch=patch,
        workdir=str(workdir),
        context_id=_CONTEXT_ID,
        run_id=_RUN_ID,
        runtime_identity=_RUNTIME_IDENTITY,
        pub_socket=boundary,
    )
    boundary.bind(context)
    set_sandbox_ctx(SandboxCtxBus(context))
    namespace = TaskExecutionNamespace(
        context,
        kernel_ns=build_system_namespace(context, [], {}),
    )
    context.namespace_ref = namespace
    namespace.update_kernel(
        "probe",
        Module(
            ctx=context,
            name="perdura.probe",
            tool_names=["apply"],
            short_name="probe",
            tool_descriptions={"apply": "Apply one external effect."},
            tool_signatures={"apply": "probe.apply() -> dict"},
            tool_instances={"apply": _ApplyEffect()},
        ),
    )
    return context, namespace


async def _run_decision_program(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    effect: _ScriptedEffect,
) -> tuple[TaskExecutionNamespace, _HostBoundary]:
    boundary = _HostBoundary(effect, tmp_path)

    async def capture(
        _process: object,
        message: WireMessage,
        *,
        deadline: LocalDeadline,
    ) -> None:
        del deadline
        boundary.deliver(message)

    monkeypatch.setattr(process_ipc, "send", capture)
    context, namespace = _sandbox_runtime(tmp_path / "workdir", boundary)
    try:
        await exec_step_flow(
            {
                "seq": 1,
                "submission_token": "step-typed-failure",
                "submission_kind": SandboxSubmissionKind.AGENT_STEP.value,
                "first_operation_ordinal": FIRST_SANDBOX_OPERATION_ORDINAL,
                "code": _DECISION_PROGRAM,
                "line_offset": 1,
                "deadline_at": time.time() + 30.0,
                "kill_at": time.time() + 35.0,
                "text_output_spool": ".perdura/step-typed-failure.txt",
            },
            namespace,
            context,
            ToolMaps(),
        )
    finally:
        set_sandbox_ctx(None)
        await boundary.process.aclose()
    return namespace, boundary


@pytest.mark.anyio
async def test_a_recorded_failure_reaches_agent_code_as_a_retry_safe_type(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refused = SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("kernel_operation_refused"),
        developer=DeveloperDiagnostic(summary="memory entry was not found"),
        agent_sentence="memory entry was not found",
        details={},
    )
    namespace, boundary = await _run_decision_program(
        tmp_path,
        monkeypatch,
        _ScriptedEffect(outcome=RecordedSyscallFailure(error=refused)),
    )

    assert boundary.exec_result()["exit"] == "normal"
    assert namespace["decision"] == {
        "branch": "safe_to_retry",
        "code": "kernel_operation_refused",
        "category": "external",
    }
    assert boundary.effect_reply()["outcome"]["kind"] == "failed"


@pytest.mark.anyio
async def test_an_untrusted_effect_reaches_agent_code_as_an_unknown_outcome(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace, boundary = await _run_decision_program(
        tmp_path,
        monkeypatch,
        _ScriptedEffect(error=RuntimeError("provider connection lost")),
    )

    assert boundary.exec_result()["exit"] == "normal"
    assert namespace["decision"] == {
        "branch": "verify_before_retry",
        "code": "effect_terminal_unavailable",
        "category": "external",
    }
    assert boundary.effect_reply()["outcome"]["kind"] == "outcome_unknown"


@pytest.mark.anyio
async def test_a_succeeding_effect_raises_nothing_the_agent_must_catch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    namespace, boundary = await _run_decision_program(
        tmp_path,
        monkeypatch,
        _ScriptedEffect(),
    )

    assert boundary.exec_result()["exit"] == "normal"
    assert namespace["decision"] == {"branch": "no_failure_raised"}
    assert namespace["outcome"] == {"applied": True}
    assert boundary.effect_reply()["outcome"]["kind"] == "succeeded"


pytestmark = pytest.mark.contract_family("runtime.sandbox")
