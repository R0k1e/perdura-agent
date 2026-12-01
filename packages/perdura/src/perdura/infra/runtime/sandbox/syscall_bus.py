"""Sandbox-side syscall bus — VFS-style sys_* functions.

All state is held in SandboxProcessContext, not module-level globals.

Wire format (JSON, PUB socket, topic = f"{task_id}:{json}"):
  {
    "type": "syscall_request",
    "operation_id": "<operation-key>",
    "step_id": "<step-id>",
    "deadline_at": <epoch-seconds float>,
    "name": "web.request_start",
    "tool_name": "<tool-name, or null>",
    "tool_effect": "<declared effect of that tool, or null>",
    "arguments": {"url": "..."},
    "trace_context": "<W3C traceparent, or null>"
  }

Every syscall_request is built by build_syscall_request so the host-mandated
deadline_at and trace_context are always present.

Kernel responds via CMD_SUB with the operation's recorded outcome:
  {
    "type": "syscall_result",
    "operation_id": "<operation-key>",
    "outcome": {"kind": "succeeded", "result": {"value": ...}}
  }
  {
    "type": "syscall_result",
    "operation_id": "<operation-key>",
    "outcome": {"kind": "outcome_unknown", "error": {...}}
  }

The outcome kind selects the Agent-facing exception, so a failure that leaves
the external effect possibly applied is a different type from one that proves
it did not.

Whether the kernel suspends the agent internally (e.g. a secret request
awaiting user input, or an access approval) is transparent to the sandbox —
it just awaits a Future like any other call.

Recorded outcomes are owned by the host syscall handler. The sandbox always
sends a request identified by canonical StepId plus operation ordinal.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from typing import (
    TYPE_CHECKING,
    Any,  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
)

import anyio
from anyio import to_thread
from loguru import logger
from perdura.abi.execution.agent_failure import (
    CallOutcome,
    call_outcome_sentence,
)
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.python_value import HandleResultRef, PythonValueTransfer
from perdura.abi.execution.sandbox import SuspendSignal
from perdura.abi.execution.syscall import (
    AUTHORIZATION_WAIT_DEFERRED,
    OperationOutcomeUnknown,
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    operation_failure,
)
from perdura.abi.execution.tool_outcome import (
    TOOL_OUTCOME_ARGUMENT,
    TOOL_OUTCOME_SYSCALL,
    ToolOutcomeReport,
)
from perdura.abi.json import JsonValue
from perdura.abi.tool.documentation_snapshot import (
    ToolDocsSnapshot,
    parse_tool_docs_snapshot,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.results import strip_implementation_traceback
from perdura.infra.runtime.sandbox.blob_store import (
    read_shm,
    shared_blob_journal_directory,
    write_python_value_shm,
)
from perdura.infra.runtime.sandbox.step_verdict import (
    RecordedStepVerdict,
    StepVerdictKind,
)
from perdura.kernel.execution.handle_registry import (
    resolve_declared_handle_class,
    restore_declared_handle_result,
)
from perdura.kernel.execution.namespace_state import StepRuntimeBinding
from perdura.kernel.execution.observation_render import (
    VALUE_EXCERPT_CHARS,
    build_value_excerpt,
)
from perdura.kernel.execution.public_value_projection import project_runtime_leaf
from perdura.kernel.execution.python_value import ReturnedHandleTransfer
from perdura.primitive.identities import ContextId, RunId
from pydantic import TypeAdapter, ValidationError

# Type-boundary rationale: syscall values are external process-protocol messages whose concrete
# result schema is owned by the registered kernel resource driver.
type SyscallBoundaryValue = Any

_RECORDED_SYSCALL_OUTCOME = TypeAdapter(RecordedSyscallOutcome)

_CALL_LABEL: ContextVar[str | None] = ContextVar("perdura_call_label", default=None)


@contextmanager
def call_label_scope(label: str) -> Iterator[None]:
    """Name the visible call whose syscalls run inside this scope.

    The label is built where the call's secret parameters are known, so a
    sentence about the call can show its arguments already masked.
    """

    token = _CALL_LABEL.set(label)
    try:
        yield
    finally:
        _CALL_LABEL.reset(token)


if TYPE_CHECKING:
    from perdura.abi.execution.namespace import ITaskExecutionNamespace
    from perdura.infra.runtime.sandbox.process_state import (
        SandboxProcessContext,
        _ToolInvocation,
    )


def _json_default(obj: SyscallBoundaryValue) -> SyscallBoundaryValue:
    return project_runtime_leaf(obj)


def write_msg(
    ctx: SandboxProcessContext, msg: dict[str, Any]
) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    """Enqueue a message for delivery to the parent process via ZMQ PUSH.

    Uses ctx.write_queue (a SimpleQueue drained by a dedicated writer thread)
    so that ZMQ backpressure (HWM) never blocks the asyncio event loop,
    eliminating the PUSH/PULL deadlock risk that exists when send_multipart()
    is called directly from async code.

    Falls back to ctx.pub_socket.send_multipart() when write_queue is None
    (e.g. in unit tests that mock pub_socket without setting up the writer thread).
    """
    message_type = msg.get("type")
    if message_type == "exec_result":
        msg = {**msg, "assert_executed": ctx.step_assert_executed}
    sequenced_message = msg
    # exec_result settles the Host wait even when prepare never minted a Step
    # identity, so it is sequenced without current_step_id.
    if message_type == "exec_result" or (
        ctx.current_step_id is not None
        and message_type in {"syscall_request", "terminal_log"}
    ):
        sequenced_message = {
            **msg,
            "execution_sequence": ctx._execution_message_sequence + 1,
        }
    payload = json.dumps(
        sequenced_message,
        ensure_ascii=False,
        default=_json_default,
    ).encode()
    # Consumed only once the message serialized, so a message that never left
    # leaves no gap in the sequence the Host reads.
    if sequenced_message is not msg:
        ctx._execution_message_sequence += 1
    if ctx.write_queue is not None:
        ctx.write_queue.put([ctx.ipc_capability.encode(), payload])
    else:
        ctx.pub_socket.send_multipart([ctx.ipc_capability.encode(), payload])
    if message_type == "exec_result":
        ctx.exec_result_sent = True


def build_syscall_request(
    ctx: SandboxProcessContext,
    *,
    operation_id: str,
    name: str,
    args: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    tool_name: str | None = None,
    invocation_key: str | None = None,
    tool_effect: str | None = None,
) -> dict[str, Any]:
    """Single authority for the syscall_request wire message.

    Every syscall_request must carry deadline_at and trace_context. The host uses deadline_at
    to bound its reply send, and trace_context to parent the
    syscall span under the originating task trace, so all callers go through
    here.

    Also carries `resolved_file_writes`: any write-capture entry
    this Step has already fully resolved but not yet surfaced to the Host
    rides along on this same outgoing message, via
    `SandboxProcessContext.take_resolved_writes_for_early_carry`. This is the
    single point every syscall_request passes through, so it is the single
    point that offers a resolved write an earlier ride out -- no separate IPC
    round trip is added.
    """
    return {
        "type": "syscall_request",
        "operation_id": operation_id,
        "step_id": ctx.current_step_id,
        "deadline_at": ctx.current_deadline_at,
        "name": name,
        "tool_name": tool_name,
        "invocation_key": invocation_key,
        "tool_effect": tool_effect,
        "arguments": args,
        "trace_context": ctx.trace_context,
        "resolved_file_writes": ctx.take_resolved_writes_for_early_carry(),
    }


async def _syscall(
    ctx: SandboxProcessContext,
    name: str,
    args: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
) -> SyscallBoundaryValue:
    """Core: send a syscall_request and await the kernel's response.

    The host commits or resolves the recorded outcome before replying. The
    sandbox has no durable operation ledger and never decides whether to repeat an effect.
    """
    return await _do_syscall(ctx, name, args)


async def _syscall_raw(
    ctx: SandboxProcessContext,
    name: str,
    args: dict[str, Any],
) -> object | None:
    """Return the structured syscall success payload."""
    return _decode_syscall_reply(
        await _syscall(ctx, name, args),
        name=name,
    )


def _decode_syscall_reply(
    reply: object | None,
    *,
    name: str,
) -> object | None:
    """Return a canonical success value or raise the outcome's own exception.

    The kind the host recorded selects the exception class, so an Agent decides
    what to do next from a type rather than from the summary text: only
    ``OperationOutcomeUnknown`` leaves the external effect possibly applied.
    """

    outcome = _recorded_outcome(reply, name=name)
    if isinstance(outcome, RecordedSyscallSuccess):
        return outcome.result.value
    failure = operation_failure(outcome.kind, outcome.error)
    strip_implementation_traceback(failure)
    raise failure


def _recorded_outcome(
    reply: object | None,
    *,
    name: str,
) -> RecordedSyscallOutcome:
    """Return the terminal outcome the Host recorded for one syscall."""

    if not isinstance(reply, dict):
        raise RuntimeError(
            "[syscall_bus._recorded_outcome] syscall reply must be a wire "
            f"object; name={name!r} actual_type={type(reply).__name__}"
        )
    outcome_payload = reply.get("outcome")
    if not isinstance(outcome_payload, dict):
        raise RuntimeError(
            "[syscall_bus._recorded_outcome] syscall reply must carry a "
            f"recorded outcome; name={name!r} "
            f"operation_id={reply.get('operation_id')!r} "
            f"actual_type={type(outcome_payload).__name__}"
        )
    try:
        return _RECORDED_SYSCALL_OUTCOME.validate_python(outcome_payload)
    except ValidationError as error:
        raise RuntimeError(
            "[syscall_bus._recorded_outcome] syscall reply carries an "
            f"outcome the ABI does not define; name={name!r} "
            f"operation_id={reply.get('operation_id')!r} reason={error}"
        ) from error


def _stopped_waiting_for_approval(reply: object) -> bool:
    """Whether the Host settled this call because its Step must end waiting."""

    if not isinstance(reply, dict):
        return False
    outcome = reply.get("outcome")
    if not isinstance(outcome, dict) or outcome.get("kind") != "cancelled":
        return False
    error = outcome.get("error")
    return isinstance(error, dict) and error.get("code") == AUTHORIZATION_WAIT_DEFERRED


async def _do_syscall(
    ctx: SandboxProcessContext,
    name: str,
    args: dict[
        str, Any
    ],  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
) -> SyscallBoundaryValue:
    """Send one syscall request over ZMQ and await the host-owned outcome."""
    operation_id = ctx.next_operation_id()
    fut: asyncio.Future[
        Any
    ] = (  # Type-boundary rationale: generic future/coroutine; payload type determined by caller at runtime
        asyncio.get_running_loop().create_future()
    )  # Type-boundary rationale: syscall payload is protocol-defined at call site; Future carries driver-specific result
    ctx.pending_syscalls[str(operation_id)] = fut

    logger.debug(f"[syscall_bus] syscall name={name!r} operation_id={operation_id}")
    ctx.record_syscall_issued(name=name, operation_id=operation_id)
    tool_frame = ctx.current_tool()
    write_msg(
        ctx,
        build_syscall_request(
            ctx,
            operation_id=str(operation_id),
            name=name,
            args=args,
            tool_name=tool_frame.tool_name if tool_frame is not None else None,
            invocation_key=(
                tool_frame.invocation_key if tool_frame is not None else None
            ),
            tool_effect=(
                None
                if tool_frame is None or tool_frame.effect is None
                else tool_frame.effect.value
            ),
        ),
    )

    timeout = ctx.step_timeout
    try:
        if timeout:
            try:
                with anyio.fail_after(timeout):
                    result = await fut
            except TimeoutError as err:
                # The request was already published; giving up on the reply
                # says nothing about whether the effect ran, so the Agent is
                # told the one outcome a blind retry can duplicate.
                raise OperationOutcomeUnknown(
                    SyscallError(
                        category=SyscallErrorCategory.TIMEOUT,
                        code=SyscallErrorCode("sandbox_reply_deadline_expired"),
                        developer=DeveloperDiagnostic(
                            summary=(
                                f"syscall {name!r} produced no reply within "
                                f"{timeout}s; the effect may have run"
                            )
                        ),
                        agent_sentence=call_outcome_sentence(
                            _CALL_LABEL.get()
                            or (None if tool_frame is None else tool_frame.tool_name)
                            or name,
                            CallOutcome.OUTCOME_UNKNOWN,
                            "no reply arrived within its deadline",
                        ),
                        expected=True,
                        details={
                            "name": name,
                            "operation_id": str(operation_id),
                            "timeout_seconds": timeout,
                        },
                    )
                ) from err
        else:
            result = await fut
        logger.debug(f"[syscall_bus] result operation_id={operation_id} ok")
        ctx.record_syscall_settled(operation_id)
        if _stopped_waiting_for_approval(result):
            # The verdict is recorded before the raise, like a suspend: code
            # that catches the signal cannot keep the Step running past it.
            ctx.step_verdict = RecordedStepVerdict(
                kind=StepVerdictKind.SUSPEND, awaiting_approval=True
            )
            raise SuspendSignal()
        return result
    finally:
        ctx.pending_syscalls.pop(str(operation_id), None)


async def send_tool_outcome_report(
    ctx: SandboxProcessContext,
    report: ToolOutcomeReport,
) -> None:
    """Raise the one syscall carrying what a visible Tool call produced.

    The Host records the report itself as this operation's terminal fact, so a
    reported failure is the answer this crossing asked for rather than a
    failure of the crossing. Only an outcome proving the report never landed
    raises, because then the Host holds no record of the call at all.
    """

    reply = await _syscall(
        ctx,
        str(TOOL_OUTCOME_SYSCALL),
        {TOOL_OUTCOME_ARGUMENT: report.model_dump(mode="json")},
    )
    outcome = _recorded_outcome(reply, name=str(TOOL_OUTCOME_SYSCALL))
    if isinstance(outcome, RecordedSyscallSuccess | RecordedSyscallFailure):
        return
    failure = operation_failure(outcome.kind, outcome.error)
    strip_implementation_traceback(failure)
    raise failure


async def sys_call(
    ctx: SandboxProcessContext,
    resource_type: str,
    args: dict[str, Any]
    | None = None,  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
) -> SyscallBoundaryValue:
    """The one kernel-crossing verb — a named one-shot kernel op.

    Every kernel crossing is a named ``sys_call(op, args)``; stateful/durable
    resources are reached by driver-named ops carrying a typed identity token.
    """
    return await _syscall_raw(ctx, resource_type, args or {})


class SandboxCtxBus:
    """Adapter exposing ISandboxCtx methods over a SandboxProcessContext instance.

    Passed to Tool.setup() so tool files never need to import from sandbox/.
    Satisfies ISandboxCtx structurally (duck typing / Protocol).
    """

    def __init__(self, ctx: SandboxProcessContext) -> None:
        self._inner = ctx

    @property
    def context_id(self) -> ContextId:
        return self._inner.context_id

    @property
    def run_id(self) -> RunId | None:
        return self._inner.run_id

    @property
    def workdir(self) -> str:
        """The absolute workdir for the agent that owns this sandbox context."""
        return self._inner.workdir

    @property
    def private(self) -> str:
        """The absolute Task-private root for non-workspace tool outputs."""
        return self._inner.private_root

    @property
    def media_inputs_root(self) -> str:
        """Where built-in media tools keep the raw values `file.show` was given."""
        return self._inner.media_inputs_root

    @property
    def timezone_name(self) -> str | None:
        raw_value = self._inner.patch.get("timezone_name")
        if not isinstance(raw_value, str):
            return None
        normalized_value = raw_value.strip()
        return normalized_value or None

    @property
    def execution_mode(self) -> str:
        raw_value = self._inner.patch.get("execution_mode")
        if raw_value == "code":
            return "code"
        return "agent_step"

    @property
    def current_output_buf(self) -> SyscallBoundaryValue:
        return self._inner.current_output_buf

    @property
    def namespace_ref(self) -> ITaskExecutionNamespace | None:
        return self._inner.namespace_ref

    @property
    def tool_docs_snapshot(self) -> ToolDocsSnapshot | None:
        return parse_tool_docs_snapshot(self._inner.patch.get("tool_docs_snapshot"))

    async def sys_call(
        self, op: str, args: dict[str, Any] | None = None
    ) -> SyscallBoundaryValue:
        return await sys_call(self._inner, op, args)

    def restore_local_handle(self, reference: HandleResultRef) -> BaseHandle:
        return restore_declared_handle_result(reference, source_operation_id=None)

    def export_python_value(self, value: object) -> PythonValueTransfer:
        shared_memory_uid = write_python_value_shm(
            value,
            namespace=self._inner.blob_namespace,
            journal_directory=shared_blob_journal_directory(self._inner.patch),
        )
        write_msg(
            self._inner,
            {
                "type": "shm_created",
                "uid": shared_memory_uid,
                "purpose": "python_value_transfer",
                "context_id": str(self._inner.context_id),
                "run_id": self._inner.run_id,
                "request_id": None,
            },
        )
        return PythonValueTransfer(
            shared_memory_uid=shared_memory_uid,
        )

    def value_excerpt(self, value: object) -> str:
        return build_value_excerpt(value, VALUE_EXCERPT_CHARS)

    async def import_python_value(
        self,
        transfer: PythonValueTransfer,
    ) -> object:
        value = await to_thread.run_sync(
            lambda: read_shm(
                transfer.shared_memory_uid, namespace=self._inner.blob_namespace
            ),
        )
        write_msg(
            self._inner,
            {
                "type": "shm_consumed",
                "uid": transfer.shared_memory_uid,
            },
        )
        if isinstance(value, ReturnedHandleTransfer):
            reference = value.reference
            handle_class = resolve_declared_handle_class(reference.handle_type)
            handle = handle_class.model_validate(
                {field.name: field.value for field in reference.identity}
            )
            if not isinstance(handle, BaseHandle):
                raise TypeError("Returned Handle type must implement BaseHandle")
            if reference.owner_context_id is not None:
                if value.source_operation_id is None:
                    raise ValueError(
                        "Run-returned Handle requires its source operation"
                    )
                handle._result_owner_context_id = reference.owner_context_id
                handle._result_owner_run_id = reference.owner_run_id
                handle._result_source_operation_id = value.source_operation_id
            return handle
        return value

    def record_suspend_request(self, *, timeout_seconds: float | None = None) -> None:
        self._inner.step_verdict = RecordedStepVerdict(
            kind=StepVerdictKind.SUSPEND, timeout_seconds=timeout_seconds
        )

    def mark_work_item_started(self, item_id: str) -> None:
        self._inner.mark_work_item_started(item_id)

    def mark_work_item_terminal(self, item_id: str) -> None:
        self._inner.mark_work_item_terminal(item_id)

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        self._inner.register_grounded_write_grant(path=path, sha256=sha256)

    def visible_message(self, message_id: str) -> object | None:
        namespace = self._inner.namespace_ref
        if namespace is None or "me" not in namespace._kernel_ns:
            return None
        binding = namespace._kernel_ns["me"]
        if not isinstance(binding, StepRuntimeBinding):
            return None
        return binding.visible_message(message_id)

    def tool_scope(
        self,
        tool_name: str,
        effect: ToolEffect | None,
    ) -> AbstractContextManager[_ToolInvocation]:
        return self._inner.tool_scope(tool_name, effect)

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        await self._inner.report_tool_outcome(report)

    def append_tool_call(
        self,
        *,
        invocation: _ToolInvocation,
        args: object,
        result: JsonValue,
        duration_ms: float,
        error: str | None,
    ) -> None:
        self._inner.append_tool_call(
            invocation=invocation,
            args=args,
            result=result,
            duration_ms=duration_ms,
            error=error,
        )
