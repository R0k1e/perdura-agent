"""Typed handling for the externally defined sandbox process protocol.

Type-boundary rationale: ``Any`` is confined to raw cross-process messages whose shape is selected
by the sandbox protocol peer; every value is validated or normalized before it
enters Kernel or Application models.
"""

from __future__ import annotations

import asyncio
import dataclasses
import os
from collections.abc import Callable, Coroutine, Mapping
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
import anyio.to_thread
from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_read_capture import (
    CapturedSourceReads,
)
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.sandbox import (
    AuthorizationWaitSuspended,
    SyscallHandlerStepAbort,
)
from perdura.abi.execution.syscall import (
    CodeRunOperationOrigin,
    RecordedSyscallCancelled,
    RecordedSyscallFailure,
    RecordedSyscallOutcomeUnknown,
    SandboxSyscallReply,
    SandboxSyscallRequest,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallName,
)
from perdura.abi.execution.syscall_wait import (
    AUTHORIZATION_WAIT_LEFT_OPEN,
    SYSCALL_WAIT_ABANDONED,
    SYSCALL_WAITS_FOR_APPROVAL,
    WAIT_ONLY_SYSCALLS,
    bind_code_end,
    bind_person_asked,
    bind_wait_abandonment,
)
from perdura.abi.json import JsonValue
from perdura.abi.plugin.provider_stream_liveness import provider_stop_marked
from perdura.abi.tool.effect import ToolEffect
from perdura.infra.process.process_broker import ProcessBrokerLost
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CODE_RUN_OWN_END,
    CODE_RUN_RESULT,
    CODE_RUN_TASK_FAILURE,
    CodeRunTaskFailure,
    parse_code_run_result,
)
from perdura.infra.runtime.sandbox.sandbox_channel import SandboxChannelClosed
from perdura.infra.runtime.sandbox.send_places import (
    SendPlace,
    bind_send_place,
    channel_of_send,
)
from perdura.infra.telemetry import otel as observability_otel
from perdura.kernel.execution.python_value import PythonValueGraph
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
)
from perdura.primitive.identities import (
    ContextId,
    MessageId,
    OperationId,
    StepId,
)
from pydantic import (
    BaseModel,
)

if TYPE_CHECKING:
    from perdura.abi.execution.sandbox import OnSyscallCallback
    from perdura.infra.runtime.sandbox.process import SandboxProcess

# Surrounds the handling of one call: the claim of its code, and what is set once
# that code has ended.
type CallPlace = Callable[
    [MessageId, anyio.Event | None], AbstractAsyncContextManager[None]
]
type TellTaskFailure = Callable[
    [MessageId, CodeRunTaskFailure], Coroutine[object, object, None]
]


@dataclass(frozen=True)
class SandboxBoundaryFailure:
    location: str
    reason: str
    context: str

    def render(self) -> str:
        return f"location={self.location}; reason={self.reason}; context={self.context}"


@dataclass(frozen=True)
class UnexpectedExitDiagnostic:
    """Best-effort host context captured when a sandbox subprocess exit is unexpected.

    asyncio's child reaping exposes only a returncode, never who sent the
    signal, so this cannot name the sender. It instead answers "was this
    isolated, or part of a wider event" from data the Host already tracks or
    can cheaply read; any field is ``None`` where that data is unavailable
    (e.g. ``/proc`` does not exist on this platform).
    """

    sibling_live_count: int | None
    host_load1: float | None
    host_mem_available_kb: int | None

    def render(self) -> str:
        return (
            f"sibling_live_count={self.sibling_live_count!r} "
            f"host_load1={self.host_load1!r} "
            f"host_mem_available_kb={self.host_mem_available_kb!r}"
        )


def _read_proc_meminfo_available_kb() -> int | None:
    try:
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def capture_unexpected_exit_diagnostic(
    proc: SandboxProcess,
) -> UnexpectedExitDiagnostic:
    """Snapshot host context at the moment an unexpected exit is detected.

    Every source here is either already-tracked bookkeeping or a
    platform-specific read that is unavailable outside Linux (this
    repository's own macOS dev/CI runs included); a missing source reports
    ``None`` rather than failing the exit watcher over telemetry.
    """
    registry = proc._process_registry
    sibling_live_count = registry.live_count if registry is not None else None
    try:
        host_load1 = os.getloadavg()[0]
    except OSError:
        host_load1 = None
    return UnexpectedExitDiagnostic(
        sibling_live_count=sibling_live_count,
        host_load1=host_load1,
        host_mem_available_kb=_read_proc_meminfo_available_kb(),
    )


def _normalize_syscall_result_message(msg: dict[str, Any]) -> dict[str, Any]:
    """Project the reply's success payload onto the JSON wire vocabulary."""
    normalized = dict(msg)
    outcome = msg.get("outcome")
    if not isinstance(outcome, dict) or "result" not in outcome:
        return normalized
    normalized_outcome = dict(outcome)
    normalized_outcome["result"] = _to_syscall_json_value(outcome["result"])
    normalized["outcome"] = normalized_outcome
    return normalized


def _to_syscall_json_value(value: object) -> JsonValue:
    """Project an external syscall result onto the JSON wire vocabulary."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Enum):
        return _to_syscall_json_value(value.value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (list, tuple)):
        return [_to_syscall_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _to_syscall_json_value(item) for key, item in value.items()}
    if isinstance(value, BaseModel):
        projected_model = {
            key: _to_syscall_json_value(item)
            for key, item in value.model_dump().items()
        }
        projected_model["__type__"] = type(value).__name__
        return projected_model
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        projected_dataclass = {
            field.name: _to_syscall_json_value(getattr(value, field.name))
            for field in dataclasses.fields(value)
        }
        projected_dataclass["__type__"] = type(value).__name__
        return projected_dataclass
    return repr(value)


def _track_syscall_task(
    proc: SandboxProcess,
    task: asyncio.Task[None],
    diagnostic: str,
) -> None:
    proc._syscall_tasks.add(task)
    task.set_name(diagnostic)

    def _finalize(done_task: asyncio.Task[None]) -> None:
        proc._syscall_tasks.discard(done_task)
        if done_task.cancelled():
            logger.warning(
                "[sandbox.ipc] background task cancelled | task_id={} | operation={}",
                proc._runtime_identity,
                diagnostic,
            )
            return
        exc = done_task.exception()
        if exc is None:
            return
        logger.warning(
            "[sandbox.ipc] background task failed | task_id={} | operation={} "
            "| type={} | error={}",
            proc._runtime_identity,
            diagnostic,
            type(exc).__name__,
            exc,
        )

    task.add_done_callback(_finalize)


def _handle_code_run_own_end(proc: SandboxProcess, msg: Mapping[str, object]) -> None:
    """End the waits for a person that no line of this code awaits any more."""

    ended = proc._code_run_ends.get(str(msg.get("submission_token")))
    if ended is not None:
        ended.set()


def _handle_task_failure(proc: SandboxProcess, msg: Mapping[str, object]) -> None:
    token = str(msg.get("submission_token"))
    handlers = proc._code_run_handlers.get(token)
    if handlers is None or proc._tell_task_failure is None:
        return
    failure = CodeRunTaskFailure.model_validate(msg["failure"])
    task = asyncio.create_task(proc._tell_task_failure(MessageId(token), failure))
    handlers.add(task)
    task.add_done_callback(handlers.discard)
    _track_syscall_task(proc, task, f"code_run_task_failure token={token}")


def _handle_code_run_result(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    """Settle the wait of the one CodeRun this result names.

    The result follows this CodeRun's calls and reminders. A call of a CodeRun
    beside it, such as one awaiting a person's answer, does not hold it. A call of this code
    that still waits for an approval stays open and is waited for here no more.
    """

    token = str(msg.get("submission_token"))
    ended = proc._code_run_ends.get(token)
    future = proc._code_run_futures.get(token)
    if ended is None or future is None or future.done():
        # No CodeRun waits for this one, so nothing keeps what it attaches.
        logger.debug("[sandbox.ipc] dropping a result nobody awaits | token={}", token)
        return
    ended.set()

    async def _resolve() -> None:
        preceding = tuple(proc._code_run_handlers.get(token, ()))
        try:
            if preceding:
                await asyncio.gather(*preceding, return_exceptions=True)
            attachments = msg.get("attachments", ())
            result = parse_code_run_result(
                msg,
                value=PythonValueGraph(payload=attachments[0]) if attachments else None,
            )
        except Exception as error:
            if not future.done():
                future.set_exception(error)
            return
        if not future.done():
            future.set_result(result)

    task = asyncio.create_task(_resolve())
    _track_syscall_task(proc, task, f"code_run_result token={token}")


def _handle_syscall_request(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    if getattr(proc, "_closing", False):
        logger.debug(
            "[sandbox.syscall] dropping request during close | task_id={} | operation_id={}",
            proc._runtime_identity,
            msg.get("operation_id"),
        )
        return
    if msg.get("name") in WAIT_ONLY_SYSCALLS:
        # Registered before the handler runs, so an abandonment that arrives
        # while the request is still queued is not lost.
        proc._abandoned_waits[str(msg.get("operation_id"))] = anyio.Event()
    with logger.contextualize(
        context_id=proc._context_id,
        run_id=proc._run_id,
        step_id=msg.get("step_id"),
        operation_id=msg.get("operation_id"),
    ):
        place = _send_place(proc, msg)
        with bind_send_place(place):
            task = asyncio.create_task(handle_syscall(proc, msg))
    if place is not None:
        task.add_done_callback(lambda _task: place.give_up())
    own_calls = proc._code_run_handlers.get(str(msg.get("step_id")))
    if own_calls is not None:
        own_calls.add(task)
    _track_syscall_task(
        proc, task, f"syscall_request operation_id={msg.get('operation_id')!r}"
    )


def _send_place(proc: SandboxProcess, msg: Mapping[str, object]) -> SendPlace | None:
    """The place of a send, taken in the order the calls of its code arrive."""

    places = proc._code_run_send_places.get(str(msg.get("step_id")))
    if places is None or proc._context_id is None:
        return None
    channel_id = channel_of_send(
        str(msg.get("name")), msg.get("arguments"), ContextId(str(proc._context_id))
    )
    return None if channel_id is None else places.take(channel_id)


def _handle_syscall_wait_abandoned(
    proc: SandboxProcess, msg: dict[str, object]
) -> None:
    abandoned = proc._abandoned_waits.get(str(msg.get("operation_id")))
    if abandoned is not None:
        abandoned.set()


def _handle_pending_response(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    seq_key = msg.get("_seq")
    fut = (
        proc._pending_responses.pop(seq_key)
        if seq_key and seq_key in proc._pending_responses
        else None
    )
    if fut is not None and not fut.done():
        fut.set_result(msg)


def _stderr_level_name(text: str) -> str:
    parts = text.split(" | ", 2)
    if len(parts) == 3:
        level = parts[1].strip()
        if level in {
            "TRACE",
            "DEBUG",
            "INFO",
            "SUCCESS",
            "WARNING",
            "ERROR",
            "CRITICAL",
        }:
            return level.lower()
        return "warning"
    return "warning"


def crash_all_pending(proc: SandboxProcess, crash: BaseException) -> None:
    count = 0
    for future in tuple(proc._code_run_futures.values()):
        if not future.done():
            future.set_exception(crash)
            count += 1
    for pending_fut in proc._pending_responses.values():
        if not pending_fut.done():
            pending_fut.set_exception(crash)
            count += 1
    proc._pending_responses.clear()
    for task in tuple(proc._syscall_tasks):
        if not task.done():
            task.cancel()
            count += 1
    if count:
        logger.error(
            f"[sandbox] crash_all_pending: failed {count} future(s) task_id={proc._runtime_identity}: {crash}"
        )


_SYNC_RESPONSE_TYPES = frozenset(
    {
        "dump_current_task_namespace_ok",
        "dump_current_task_namespace_error",
        "restore_current_task_namespace_ok",
        "restore_current_task_namespace_error",
        "observe_data_plane_namespace_ok",
        "observe_data_plane_namespace_error",
    }
)


_DISPATCH_BY_MESSAGE_TYPE: dict[
    str,
    Callable[[SandboxProcess, dict[str, Any]], None],
] = {
    CODE_RUN_OWN_END: _handle_code_run_own_end,
    CODE_RUN_RESULT: _handle_code_run_result,
    CODE_RUN_TASK_FAILURE: _handle_task_failure,
    "syscall_request": _handle_syscall_request,
    SYSCALL_WAIT_ABANDONED: _handle_syscall_wait_abandoned,
}


def dispatch_message(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    mtype = msg.get("type")
    handler = _DISPATCH_BY_MESSAGE_TYPE.get(str(mtype))
    if handler is not None:
        handler(proc, msg)
        return

    if str(mtype) in _SYNC_RESPONSE_TYPES:
        _handle_pending_response(proc, msg)


async def stderr_logger(proc: SandboxProcess) -> None:
    bootstrap = proc._bootstrap
    stderr = bootstrap.stderr if bootstrap is not None else None
    if bootstrap is None or stderr is None:
        raise RuntimeError(
            "subprocess or stderr not available in _pipe_stderr_to_logger"
        )
    try:
        while True:
            line = await stderr.readline()
            if not isinstance(line, bytes) or line == b"":
                break
            text = line.decode(errors="replace").rstrip()
            if not text:
                continue
            proc._stderr_lines.append(text)
            if len(proc._stderr_lines) > 200:
                proc._stderr_lines = proc._stderr_lines[-200:]
            level_name = _stderr_level_name(text)
            # The child's own routine progress is diagnostic; its warnings and
            # errors reach the Host log at their own level.
            if level_name in {"info", "success", "trace"}:
                level_name = "debug"
            level_fn = getattr(logger, level_name, logger.warning)
            with logger.contextualize(context_id=proc._context_id, run_id=proc._run_id):
                level_fn(
                    "[sandbox stderr] sandbox_pid={} {}",
                    proc.pid if proc.pid is not None else "-",
                    text,
                )
    except Exception as exc:
        logger.debug(
            f"[SandboxProcess._stderr_logger] error | type={type(exc).__name__} | error={exc}"
        )


async def exit_watcher(
    proc: SandboxProcess, crash_type: type[SandboxCrashError]
) -> None:
    if proc._bootstrap is None:
        return
    try:
        returncode = await proc._bootstrap.wait()
    except ProcessBrokerLost as error:
        returncode = None
        crash = crash_type(f"Sandbox process broker stopped: {error}")
    else:
        crash = (
            proc.cpu_ceiling_crash(returncode)
            or proc.refused_message_crash(returncode)
            or crash_type("Sandbox subprocess stopped", returncode=returncode)
        )
    if proc._exit_watcher_task is None:
        return
    expected_reason = proc._expected_process_exit_reason
    if expected_reason is None:
        # The subscribed signal reaches every use site through the lifecycle:
        # a request made before this instant is crashed here, one made after it
        # is refused by the send precondition, and the two leave no interval.
        proc._lifecycle.fail()
        crash_all_pending(proc, crash)
    if proc._stderr_logger_task is not None:
        proc._stderr_logger_task.cancel()
        await asyncio.gather(proc._stderr_logger_task, return_exceptions=True)
        proc._stderr_logger_task = None
    stderr_snippet = await proc._read_stderr_snippet()
    with logger.contextualize(
        context_id=proc._context_id,
        run_id=proc._run_id,
        sandbox_pid=proc.pid,
        returncode=returncode,
    ):
        if expected_reason is not None:
            logger.info(
                f"[sandbox] subprocess exited after expected termination "
                f"task_id={proc._runtime_identity} rc={returncode} reason={expected_reason!r}"
            )
            if stderr_snippet:
                logger.debug(
                    f"[sandbox] expected termination stderr task_id={proc._runtime_identity}: "
                    f"{stderr_snippet}"
                )
            return
        diagnostic = capture_unexpected_exit_diagnostic(proc)
        logger.error(
            f"[sandbox] subprocess exited unexpectedly task_id={proc._runtime_identity} "
            f"rc={returncode} {diagnostic.render()}\nstderr: {stderr_snippet or '(empty)'}"
        )


def _require_syscall_field(msg: dict[str, Any], key: str, *, task_id: str) -> object:
    """Read a mandatory syscall_request field, or raise a locating error.

    A missing or null field means the sender built the wire message off the
    single authority (build_syscall_request). Surfacing which field, on which
    operation, for which task turns a bare KeyError buried in a warning into a
    diagnosable failure.
    """
    if key not in msg:
        raise ValueError(
            "process_ipc.handle_syscall: syscall_request is missing required field "
            f"{key!r}; operation_id={msg.get('operation_id')!r} task_id={task_id!r} "
            f"present_keys={sorted(msg.keys())!r}"
        )
    value = msg[key]
    if value is None:
        raise ValueError(
            "process_ipc.handle_syscall: syscall_request field "
            f"{key!r} is None; operation_id={msg.get('operation_id')!r} "
            f"task_id={task_id!r}"
        )
    return value


def _validated_resolved_file_writes(
    msg: dict[str, Any], *, task_id: str
) -> tuple[CapturedFileWrite, ...]:
    """Validate writes riding this syscall_request early.

    Missing entirely defaults to empty: this field is additive to the
    syscall_request wire shape, so a peer that predates it (or a Step with
    nothing yet eligible to carry) reads as "nothing carried" rather than a
    malformed message. Every entry must already be resolved -- a still-pending
    write is never carried early.
    """
    raw = msg.get("resolved_file_writes", [])
    if not isinstance(raw, list):
        raise ValueError(
            "process_ipc.handle_syscall: resolved_file_writes must be a list; "
            f"task_id={task_id!r}"
        )
    validated = tuple(CapturedFileWrite.model_validate(entry) for entry in raw)
    for entry in validated:
        if entry.after_status is None:
            raise ValueError(
                "process_ipc.handle_syscall: resolved_file_writes entry carried "
                f"unresolved; operation_id={entry.operation_id!r} "
                f"path={entry.path!r} task_id={task_id!r}"
            )
    return validated


class _CarriedFactsNotRecorded(Exception):
    """The file writes or reads a call carries could not be recorded."""


async def _record_carried_facts(
    on_syscall: OnSyscallCallback,
    request: SandboxSyscallRequest,
    writes: tuple[CapturedFileWrite, ...],
    reads: CapturedSourceReads | None,
) -> None:
    """Record what the code did before a call, ahead of the call itself.

    Both ride the call's own message, so they cost no round trip, and a write
    that came earlier in the code also commits earlier. A call that rests on
    sources is compared with what this code read of them.
    """

    try:
        if writes:
            await on_syscall.record_resolved_writes(
                step_id=request.step_id,
                deadline_at=request.deadline_at,
                writes=writes,
            )
        if reads is not None:
            await on_syscall.record_source_reads(
                step_id=request.step_id, captured=reads
            )
    except Exception as error:
        raise _CarriedFactsNotRecorded(str(error)) from error


def _carried_facts_error(request: SandboxSyscallRequest) -> SyscallError:
    return SyscallError(
        category=SyscallErrorCategory.INTERNAL,
        code=SyscallErrorCode("earlier_file_operations_not_recorded"),
        developer=DeveloperDiagnostic(
            summary="The file operations before this call could not be recorded"
        ),
        agent_sentence=stated_text_sentence(
            None,
            "the file operations before it could not be recorded, so it did not start",
            FailureClause.DID_NOT_COMPLETE,
            subject="This call",
        ),
        details={"operation_id": str(request.operation_id)},
    )


async def handle_syscall(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    task_id = proc._runtime_identity
    wire_token = str(_require_syscall_field(msg, "step_id", task_id=task_id))
    submission = proc._code_run_submissions.get(wire_token)
    if submission is None:
        raise ValueError("Sandbox syscall does not match a running CodeRun")
    request = SandboxSyscallRequest(
        operation_id=OperationId(
            str(_require_syscall_field(msg, "operation_id", task_id=task_id))
        ),
        step_id=StepId(wire_token),
        code_run_origin=CodeRunOperationOrigin(
            claim_message_id=MessageId(str(submission.token))
        ),
        deadline_at=None,
        name=SyscallName(str(_require_syscall_field(msg, "name", task_id=task_id))),
        tool_name=(str(msg["tool_name"]) if msg.get("tool_name") else None),
        invocation_key=(
            str(msg["invocation_key"]) if msg.get("invocation_key") else None
        ),
        parent_invocation_key=msg.get("parent_invocation_key"),
        source_line=msg.get("source_line"),
        tool_effect=(
            ToolEffect(str(msg["tool_effect"])) if msg.get("tool_effect") else None
        ),
        arguments=msg.get("arguments", {}),
        based_on=tuple(msg.get("based_on") or ()),
        released_names=tuple(msg.get("released_names") or ()),
    )
    resolved_writes = _validated_resolved_file_writes(msg, task_id=task_id)
    source_reads = (
        None
        if msg.get("source_reads") is None
        else CapturedSourceReads.model_validate(msg["source_reads"])
    )
    trace_context: str | None = msg.get("trace_context")

    logger.debug(
        "[sandbox.syscall] operation_id={} name={!r}",
        request.operation_id,
        request.name,
    )

    # AOP seam: parent this syscall's processing span under the task trace the
    # sandbox threaded through the exec message (trace_context), so sandbox
    # syscalls appear as children of the originating task trace rather than as
    # orphaned roots. Purely observability — removing the span changes nothing
    # about what is executed or how many times.
    parent_trace_context = observability_otel.extract_trace_context(trace_context)
    tracer = observability_otel.get_tracer()
    step_abort: SyscallHandlerStepAbort | None = None
    syscall_span_attributes: dict[str, str] = {
        "perdura.runtime_identity": proc._runtime_identity,
        "syscall.name": request.name,
        "syscall.operation_id": request.operation_id,
    }
    if proc._run_id is not None:
        syscall_span_attributes["perdura.run_id"] = str(proc._run_id)
        syscall_span_attributes["perdura.context_id"] = str(proc._context_id)
    try:
        with tracer.start_as_current_span(
            "sandbox.syscall",
            context=parent_trace_context,
            attributes=syscall_span_attributes,
        ) as span:
            if proc._on_syscall is None:
                logger.warning(
                    "[sandbox.syscall] operation_id={} name={!r}: no handler registered",
                    request.operation_id,
                    request.name,
                )
                reply = SandboxSyscallReply(
                    operation_id=request.operation_id,
                    outcome=RecordedSyscallFailure(
                        error=_syscall_boundary_error(
                            RuntimeError("syscall handler not registered"),
                            code=SyscallErrorCode("syscall_handler_unregistered"),
                        )
                    ),
                )
            else:
                abandoned = proc._abandoned_waits.get(str(request.operation_id))
                code_end = proc._code_run_ends.get(str(request.step_id))
                try:
                    with (
                        nullcontext()
                        if abandoned is None
                        else bind_wait_abandonment(abandoned),
                        nullcontext()
                        if code_end is None
                        else bind_code_end(code_end, str(request.operation_id)),
                        bind_person_asked(
                            partial(_tell_waits_for_approval, proc, request),
                            str(request.operation_id),
                        ),
                    ):
                        await _record_carried_facts(
                            proc._on_syscall, request, resolved_writes, source_reads
                        )
                        async with (
                            nullcontext()
                            if proc._call_place is None
                            else proc._call_place(MessageId(wire_token), code_end)
                        ):
                            reply = await proc._on_syscall(request)
                except _CarriedFactsNotRecorded as unrecorded:
                    logger.opt(exception=unrecorded).warning(
                        "[SandboxProcess._handle_syscall] what the code did before "
                        "this call could not be recorded; the call did not start | "
                        "operation_id={} | task_id={}",
                        request.operation_id,
                        proc._runtime_identity,
                    )
                    reply = SandboxSyscallReply(
                        operation_id=request.operation_id,
                        outcome=RecordedSyscallCancelled(
                            error=_carried_facts_error(request)
                        ),
                    )
                except AuthorizationWaitSuspended:
                    # The operation stays at its recorded phase. A result would
                    # finish the call, and a normal return would grant it.
                    if code_end is None or provider_stop_marked():
                        logger.info(
                            "[sandbox.syscall] operation_id={} host stop suspended "
                            "the authorization wait; no result sent",
                            request.operation_id,
                        )
                        proc.abandon_step_for_suspended_authorization()
                        return
                    # The code that waited is ending and its process stays. Any
                    # cleanup code still awaiting the call stops waiting too.
                    reply = SandboxSyscallReply(
                        operation_id=request.operation_id,
                        outcome=RecordedSyscallCancelled(
                            error=_authorization_still_open(request)
                        ),
                    )
                except SyscallHandlerStepAbort as abort:
                    # The operation already reached its terminal fact, so the
                    # sandbox must still receive that fact's reply: a repeated
                    # matching operation answers from the same record, and any
                    # other reply here would violate recorded-outcome identity.
                    # The Step ends after the reply is delivered, never before.
                    logger.warning(
                        "[SandboxProcess._handle_syscall] step aborted by handler | "
                        "operation_id={} | task_id={} | type={} | error={}",
                        request.operation_id,
                        proc._runtime_identity,
                        type(abort).__name__,
                        abort,
                    )
                    span.set_status(
                        observability_otel.trace.StatusCode.ERROR,
                        description=f"{type(abort).__name__}: {abort}",
                    )
                    step_abort = abort
                    reply = abort.reply
                except Exception as exc:
                    logger.warning(
                        "[SandboxProcess._handle_syscall] dispatch failed | "
                        "operation_id={} | task_id={} | type={} | error={}",
                        request.operation_id,
                        proc._runtime_identity,
                        type(exc).__name__,
                        exc,
                    )
                    span.set_status(
                        observability_otel.trace.StatusCode.ERROR,
                        description=f"{type(exc).__name__}: {exc}",
                    )
                    # The handler owns the effect; when it dies mid-call the
                    # boundary cannot attest whether the effect ran, so the
                    # Agent is told the one outcome a blind retry can duplicate.
                    reply = SandboxSyscallReply(
                        operation_id=request.operation_id,
                        outcome=RecordedSyscallOutcomeUnknown(
                            error=_syscall_boundary_error(
                                exc,
                                code=SyscallErrorCode("syscall_handler_crashed"),
                            )
                        ),
                    )
        async with (
            proc._value_reply
            if request.name == "operation.result.read"
            else nullcontext()
        ):
            projected_reply, attachments = await proc.project_syscall_reply(
                request, reply
            )
            result_msg = _normalize_syscall_result_message(
                projected_reply.model_dump(mode="json")
            )
            result_msg["type"] = "syscall_result"
            if attachments:
                result_msg["attachments"] = attachments
            await send(proc, result_msg)
        logger.debug(
            "[sandbox.syscall] operation_id={} result sent", request.operation_id
        )
        if step_abort is not None:
            await proc.abort_code(str(request.step_id), step_abort)
    finally:
        proc._abandoned_waits.pop(str(request.operation_id), None)


def _tell_waits_for_approval(
    proc: SandboxProcess, request: SandboxSyscallRequest
) -> None:
    """Tell the code that a person decides on this call: it may take it back."""

    message = {
        "type": SYSCALL_WAITS_FOR_APPROVAL,
        "operation_id": str(request.operation_id),
    }
    _track_syscall_task(
        proc,
        asyncio.create_task(send(proc, message)),
        f"syscall_waits_for_approval operation_id={request.operation_id!r}",
    )


def _authorization_still_open(request: SandboxSyscallRequest) -> SyscallError:
    """What code that is ending reads of a call that goes on waiting without it."""

    return SyscallError(
        category=SyscallErrorCategory.POLICY,
        code=SyscallErrorCode(AUTHORIZATION_WAIT_LEFT_OPEN),
        developer=DeveloperDiagnostic(
            summary="The code ended; its call still waits for an approval"
        ),
        agent_sentence=stated_text_sentence(
            None,
            "its code ended before a person decided; its state says what became of it",
            FailureClause.DID_NOT_COMPLETE,
            subject="This call",
        ),
        details={"operation_id": str(request.operation_id)},
    )


def _syscall_boundary_error(
    error: Exception,
    *,
    code: SyscallErrorCode,
) -> SyscallError:
    """Describe a boundary failure without making a class name the contract.

    The Python class name stays a diagnostic detail: naming it as the code would
    turn every rename into a silent cross-process contract break.
    """
    details: dict[str, JsonValue] = {"exception_type": type(error).__name__}
    return SyscallError(
        category=SyscallErrorCategory.INTERNAL,
        code=code,
        developer=DeveloperDiagnostic(summary=str(error) or type(error).__name__),
        agent_sentence=stated_text_sentence(
            None,
            str(error) or type(error).__name__,
            FailureClause.DID_NOT_COMPLETE,
            subject="This call",
        ),
        details=details,
    )


async def send(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    channel = proc._channel
    if msg.get("type") in {"syscall_result", SYSCALL_WAITS_FOR_APPROVAL} and (
        proc._closing or channel is None
    ):
        logger.debug(
            "[sandbox.syscall] dropping late result during close | task_id={} | operation_id={}",
            proc._runtime_identity,
            msg.get("operation_id"),
        )
        return
    if channel is None:
        raise SandboxChannelClosed("the sandbox has no open channel")
    await channel.send(msg)
