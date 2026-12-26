"""Sandbox-side syscall bus — VFS-style sys_* functions.

All state is held in SandboxProcessContext, not module-level globals.

Wire format, one JSON object per frame of the sandbox channel:
  {
    "type": "syscall_request",
    "operation_id": "<operation-key>",
    "step_id": "<step-id>",
    "name": "web.request",
    "tool_name": "<tool-name, or null>",
    "tool_effect": "<declared effect of that tool, or null>",
    "arguments": {"url": "..."},
    "trace_context": "<W3C traceparent, or null>"
  }

Every syscall_request is built by build_syscall_request so trace_context is
always present.

The Host answers with the operation's recorded outcome:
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
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar, copy_context
from typing import (
    TYPE_CHECKING,
    Any,  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
)
from uuid import uuid4

import greenback
from loguru import logger
from perdura.abi.execution.context_operation_names import ContextHostOperation
from perdura.abi.execution.file_write_capture import WriteContentCaptureStatus
from perdura.abi.execution.python_value import HandleResultRef, PythonValueTransfer
from perdura.abi.execution.syscall import (
    RecordedSyscallFailure,
    RecordedSyscallOutcome,
    RecordedSyscallSuccess,
    operation_failure,
)
from perdura.abi.execution.syscall_wait import (
    SYSCALL_WAIT_ABANDONED,
    WAIT_ONLY_SYSCALLS,
)
from perdura.abi.execution.tool_outcome import (
    TOOL_OUTCOME_ARGUMENT,
    TOOL_OUTCOME_SYSCALL,
    ToolOutcomeReport,
)
from perdura.abi.tool.based_on import current_references
from perdura.abi.tool.documentation_snapshot import (
    ToolDocsSnapshot,
    parse_tool_docs_snapshot,
)
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.handle import BaseHandle
from perdura.abi.tool.released_call import current_released_names
from perdura.abi.tool.results import strip_implementation_traceback
from perdura.abi.tool.submitted_handle import current_submission
from perdura.infra.runtime.sandbox.sandbox_channel import (
    MESSAGE_TEXT_LIMIT_BYTES,
    ChannelMessage,
    SandboxMessageTooLarge,
    encode_message,
)
from perdura.infra.runtime.sandbox.visible_message import (
    VisibleMessage,
    visible_message,
)
from perdura.kernel.execution.handle_registry import (
    decode_declared_handle,
)
from perdura.kernel.execution.namespace_generation import dump_namespace, load_namespace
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


async def _run_in_thread_unabandoned[ThreadResult](
    fn: Callable[..., ThreadResult], /, *args: object
) -> ThreadResult:
    """Run ``fn`` in a worker thread and wait for it to finish even on cancel.

    Matches ``anyio.to_thread.run_sync(..., abandon_on_cancel=False)`` without
    importing ``anyio`` into the sandbox process, so a cancelled caller never
    leaves the worker thread still reading a buffer or resource it owns.
    """

    loop = asyncio.get_running_loop()
    context = copy_context()
    future = loop.run_in_executor(None, context.run, fn, *args)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.shield(future)
            except asyncio.CancelledError:
                continue
            except Exception as error:
                logger.debug(
                    f"[syscall_bus] off-thread decode failed during cancel: {error!r}"
                )
                break
        if not future.cancelled():
            future.exception()
        raise


def _json_default(obj: SyscallBoundaryValue) -> SyscallBoundaryValue:
    return project_runtime_leaf(obj)


def write_msg(
    ctx: SandboxProcessContext, msg: dict[str, Any]
) -> None:  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
    """Queue one message to the Host on the channel's writer thread.

    The thread sends it, so a Host that reads slowly never blocks this
    process's event loop, and a held loop never holds a queued message.
    """
    writer = ctx.channel_writer
    if writer is None:
        raise RuntimeError("the sandbox channel is not open")
    try:
        parts = _encode(msg)
    except SandboxMessageTooLarge:
        parts = _encode(_without_file_texts(msg))
    writer.put(parts)


def _encode(msg: ChannelMessage) -> list[bytes | memoryview]:
    return encode_message(
        msg, default=_json_default, text_limit=MESSAGE_TEXT_LIMIT_BYTES
    )


def _without_file_texts(msg: ChannelMessage) -> ChannelMessage:
    """The message with every recorded write, but not the text of its files.

    The writes of one CodeRun can hold more text than one message may. Each
    stays recorded with its digests, as one file over the capture limit does.
    """

    captured, over = (
        WriteContentCaptureStatus.CAPTURED,
        WriteContentCaptureStatus.OVER_THRESHOLD.value,
    )
    reduced = dict(msg)
    for key in ("file_writes", "resolved_file_writes"):
        if key in msg:
            reduced[key] = [
                {
                    **write,
                    **{
                        name: value
                        for side in ("before", "after")
                        if write[f"{side}_status"] == captured
                        for name, value in (
                            (f"{side}_status", over),
                            (f"{side}_text", None),
                        )
                    },
                }
                for write in msg[key]
            ]
    return reduced


def build_syscall_request(
    ctx: SandboxProcessContext,
    *,
    operation_id: str,
    name: str,
    args: dict[
        str, Any
    ],  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
    tool_name: str | None = None,
    invocation_key: str | None = None,
    tool_effect: str | None = None,
) -> dict[str, Any]:
    """Single authority for the syscall_request wire message.

    Every syscall_request must carry trace_context: the host parents the
    syscall span under the originating trace with it, so all callers go
    through here.

    Also carries `resolved_file_writes`: any write-capture entry
    this Step has already fully resolved but not yet surfaced to the Host
    rides along on this same outgoing message, via
    `SandboxProcessContext.take_resolved_writes_for_early_carry`. This is the
    single point every syscall_request passes through, so it is the single
    point that offers a resolved write an earlier ride out -- no separate IPC
    round trip is added.

    A call that states what it rests on carries those references, and with
    them the versions this code has read and not yet reported.
    """
    based_on = (
        ()
        if name == TOOL_OUTCOME_SYSCALL or name in WAIT_ONLY_SYSCALLS
        else current_references()
    )
    basis: dict[str, object] = {}
    if based_on:
        ctx.settle_written_sources(based_on)
        reads = ctx.take_source_reads()
        basis["based_on"] = list(based_on)
        if reads is not None:
            basis["source_reads"] = reads.model_dump(mode="json")
    if released_names := current_released_names():
        basis["released_names"] = list(released_names)
    return {
        "type": "syscall_request",
        "operation_id": operation_id,
        "step_id": ctx.current_step_id,
        "name": name,
        "tool_name": tool_name,
        "invocation_key": invocation_key,
        "tool_effect": tool_effect,
        "arguments": args,
        "trace_context": ctx.trace_context,
        "resolved_file_writes": ctx.take_resolved_writes_for_early_carry(),
        **basis,
    }


async def _syscall(
    ctx: SandboxProcessContext,
    name: str,
    args: dict[
        str, Any
    ],  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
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


async def _do_syscall(
    ctx: SandboxProcessContext,
    name: str,
    args: dict[
        str, Any
    ],  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
) -> SyscallBoundaryValue:
    """Send one syscall request over the channel and await the host-owned outcome."""
    operation_id = ctx.next_operation_id()
    fut: asyncio.Future[
        Any
    ] = (  # Type-boundary rationale: generic future/coroutine; payload type determined by caller at runtime
        asyncio.get_running_loop().create_future()
    )  # Type-boundary rationale: syscall payload is protocol-defined at call site; Future carries driver-specific result

    logger.debug(f"[syscall_bus] syscall name={name!r} operation_id={operation_id}")
    ctx.record_syscall_issued(name=name, operation_id=operation_id)
    tool_frame = ctx.current_tool()
    # Before the request leaves: its answer must find it.
    ctx.pending_syscalls[str(operation_id)] = fut
    if (submission := current_submission()) is not None:
        ctx.asking_submissions[str(operation_id)] = submission
    try:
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
    except BaseException:
        ctx.pending_syscalls.pop(str(operation_id), None)
        ctx.asking_submissions.pop(str(operation_id), None)
        raise

    # The reply is awaited as long as the call runs: a call bounds itself
    # with its own timeout, and the code that awaits it can stop awaiting.
    scope = ctx.submission_scope()
    scope.waiting_for = (
        _CALL_LABEL.get()
        or (None if tool_frame is None else tool_frame.tool_name)
        or name
    )
    try:
        try:
            result = await fut
        except asyncio.CancelledError:
            # The reply can have arrived with a value just before.
            ctx.arrived_values.pop(str(operation_id), None)
            if name in WAIT_ONLY_SYSCALLS:
                # Only the read ends; the Operation it read keeps running.
                write_msg(
                    ctx,
                    {
                        "type": SYSCALL_WAIT_ABANDONED,
                        "operation_id": str(operation_id),
                    },
                )
            raise
        finally:
            scope.waiting_for = None
        logger.debug(f"[syscall_bus] result operation_id={operation_id} ok")
        ctx.record_syscall_settled(operation_id)
        return result
    finally:
        ctx.pending_syscalls.pop(str(operation_id), None)
        ctx.asking_submissions.pop(str(operation_id), None)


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
    | None = None,  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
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

    def value_excerpt(self, value: object) -> str:
        return build_value_excerpt(value, VALUE_EXCERPT_CHARS)

    def export_python_value(self, value: object) -> PythonValueTransfer:
        transfer = PythonValueTransfer(shared_memory_uid=uuid4().hex)
        self._inner.arrived_values[transfer.shared_memory_uid] = dump_namespace(value)
        return transfer

    def restore_local_handle(self, reference: HandleResultRef) -> BaseHandle:
        return decode_declared_handle(
            reference.handle_type,
            {field.name: field.value for field in reference.identity},
        )

    def visible_message(self, message_id: str) -> VisibleMessage | None:
        return visible_message(
            greenback.await_(
                self.sys_call(
                    ContextHostOperation.HISTORY.value,
                    {"context_id": str(self._inner.context_id), "refs": [message_id]},
                )
            )
        )

    def mark_work_item_started(self, item_id: str) -> None:
        del item_id

    def mark_work_item_terminal(self, item_id: str) -> None:
        del item_id

    async def import_python_value(
        self,
        transfer: PythonValueTransfer,
    ) -> object:
        payload = self._inner.arrived_values.pop(transfer.shared_memory_uid)
        value = await _run_in_thread_unabandoned(load_namespace, payload)
        if isinstance(value, ReturnedHandleTransfer):
            reference = value.reference
            handle = self.restore_local_handle(reference)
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

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        self._inner.register_grounded_write_grant(path=path, sha256=sha256)

    def tool_scope(
        self,
        tool_name: str,
        effect: ToolEffect | None,
    ) -> AbstractContextManager[_ToolInvocation]:
        return self._inner.tool_scope(tool_name, effect)

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        await self._inner.report_tool_outcome(report)
