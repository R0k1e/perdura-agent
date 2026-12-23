"""Typed handling for the externally defined sandbox process protocol.

Type-boundary rationale: ``Any`` is confined to raw cross-process messages whose shape is selected
by the sandbox protocol peer; every value is validated or normalized before it
enters Kernel or Application models.
"""

from __future__ import annotations

import asyncio
import dataclasses
import math
import os
import time
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass
from enum import Enum
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import anyio
import anyio.to_thread
from loguru import logger
from perdura.abi.execution.agent_failure import FailureClause, stated_text_sentence
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.file_read_capture import (
    CapturedSourceReads,
)
from perdura.abi.execution.file_write_capture import CapturedFileWrite
from perdura.abi.execution.sandbox import (
    AuthorizationWaitSuspended,
    SyscallHandlerStepAbort,
)
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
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
    SYSCALL_WAIT_ABANDONED,
    WAIT_ONLY_SYSCALLS,
    bind_code_end,
    bind_wait_abandonment,
)
from perdura.abi.json import JsonValue
from perdura.abi.plugin.provider_stream_liveness import provider_stop_marked
from perdura.abi.tool.effect import ToolEffect
from perdura.abi.tool.results import ToolCallRecord
from perdura.infra.process.process_broker import ProcessBrokerLost
from perdura.infra.runtime.sandbox.blob_store import BlobPurpose
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CODE_RUN_RESULT,
    parse_code_run_result,
)
from perdura.infra.telemetry import otel as observability_otel
from perdura.kernel.execution.sandbox_errors import (
    SandboxCrashError,
)
from perdura.primitive.identities import (
    MessageId,
    OccurredAt,
    OperationId,
    StepId,
)
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

if TYPE_CHECKING:
    from perdura.infra.runtime.sandbox.process import SandboxProcess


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


class _ToolContractWire(BaseModel):
    """Exact tool contract fields emitted by the sandbox peer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    return_kind: str
    result_emission: str
    handle_type: str
    gist: str = ""
    method_name: str | None = None
    # The declared effect the call's tool scope stamped on its Operations.
    effect: ToolEffect | None = None

    @field_validator("return_kind", "result_emission")
    @classmethod
    def _require_non_empty_contract_text(cls, value: str) -> str:
        if value.strip() == "":
            raise ValueError("tool contract text must be non-empty")
        return value

    @field_validator("method_name")
    @classmethod
    def _require_non_empty_method_name(cls, value: str | None) -> str | None:
        if value is not None and value.strip() == "":
            raise ValueError("tool contract method_name must be non-empty")
        return value


class _ToolArgumentsWire(BaseModel):
    """Exact visible-tool invocation envelope emitted by the sandbox peer."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    positional: list[object] = Field(alias="args")
    kwargs: dict[str, object]
    contract: _ToolContractWire

    @field_validator("positional", mode="before")
    @classmethod
    def _require_positional_list(cls, value: object) -> object:
        if not isinstance(value, list):
            raise ValueError("tool call args must be a list")
        return value

    @field_validator("contract", mode="before")
    @classmethod
    def _require_contract_object(cls, value: object) -> object:
        if not isinstance(value, dict) or not all(
            isinstance(key, str) for key in value
        ):
            raise ValueError("tool call contract must be an object with string keys")
        return value

    @field_validator("kwargs", mode="before")
    @classmethod
    def _require_string_keyword_names(cls, value: object) -> object:
        if not isinstance(value, dict) or not all(
            isinstance(key, str) for key in value
        ):
            raise ValueError("tool call kwargs must be an object with string keys")
        return value


class _ToolCallWire(BaseModel):
    """Validated external ToolCallRecord wire payload."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    tool_name: str
    invocation_key: str
    parent_invocation_key: str | None
    source_line: Annotated[int, Field(gt=0)] | None
    args: _ToolArgumentsWire
    result: object
    duration_ms: float
    error: str | None

    @field_validator("args", mode="before")
    @classmethod
    def _require_arguments_object(cls, value: object) -> object:
        if not isinstance(value, dict) or not all(
            isinstance(key, str) for key in value
        ):
            raise ValueError("tool call args envelope must be an object")
        return value

    @field_validator("duration_ms", mode="before")
    @classmethod
    def _require_numeric_duration(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueError("tool call duration_ms must be numeric")
        return value

    @field_validator("tool_name", "invocation_key")
    @classmethod
    def _require_non_empty_identity(cls, value: str) -> str:
        if value.strip() == "":
            raise ValueError("tool call identity must be non-empty")
        return value

    @field_validator("parent_invocation_key")
    @classmethod
    def _require_non_empty_optional_identity(cls, value: str | None) -> str | None:
        if value is not None and value.strip() == "":
            raise ValueError("optional tool call identity must be non-empty")
        return value

    @field_validator("error")
    @classmethod
    def _require_non_empty_error(cls, value: str | None) -> str | None:
        if value is not None and value.strip() == "":
            raise ValueError("tool call error must be non-empty when present")
        return value

    @model_validator(mode="after")
    def _require_finite_duration(self) -> _ToolCallWire:
        if not math.isfinite(self.duration_ms) or self.duration_ms < 0:
            raise ValueError("tool call duration_ms must be finite and non-negative")
        return self


def _validated_captured_file_writes(
    msg: dict[str, Any],
) -> tuple[CapturedFileWrite, ...]:
    """Validate the W3c write-capture ledger flushed once with this exec_result.

    Missing entirely defaults to empty rather than raising: this field is
    additive to the exec_result wire shape, so a peer or fixture that predates
    it (or a Step where write capture never installed -- FILESYSTEM_ISOLATION,
    a mode that releases isolation) reads as "nothing captured" rather than a
    malformed message. When present, every entry must already be resolved: the sandbox
    flushes the ledger exactly once, after resolving every pending write, so
    an unresolved entry reaching the Host is a defect in that flush, not a
    tolerable wire condition.
    """
    raw = msg.get("file_writes", [])
    if not isinstance(raw, list):
        raise ValueError("exec_result.file_writes must be a list")
    validated = tuple(CapturedFileWrite.model_validate(entry) for entry in raw)
    for entry in validated:
        if entry.after_status is None:
            raise ValueError(
                "exec_result.file_writes: entry flushed unresolved; "
                f"operation_id={entry.operation_id!r} path={entry.path!r}"
            )
    return validated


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


def _message_sequence(msg: dict[str, Any]) -> int:
    sequence = msg.get("execution_sequence")
    if type(sequence) is not int or sequence < 1:
        raise ValueError(
            "process_ipc._message_sequence: execution message requires a "
            f"positive sequence; type={msg.get('type')!r} actual={sequence!r}"
        )
    return sequence


def _track_syscall_task(
    proc: SandboxProcess,
    task: asyncio.Task[None],
    *,
    sequence: int,
    diagnostic: str | None = None,
) -> None:
    proc._syscall_tasks.add(task)
    proc._execution_sequence_tasks[sequence] = task
    if diagnostic is not None:
        task.set_name(diagnostic)

    def _finalize(done_task: asyncio.Task[None]) -> None:
        proc._syscall_tasks.discard(done_task)
        if done_task.cancelled():
            # Retain cancelled tasks so a later exec_result cannot overtake
            # the cancellation silently.
            logger.warning(
                "[sandbox.ipc] background task cancelled | task_id={} "
                "| sequence={} | operation={}",
                proc._runtime_identity,
                sequence,
                diagnostic or "unknown",
            )
            return
        exc = done_task.exception()
        if exc is None:
            proc._execution_sequence_tasks.pop(sequence, None)
            return
        logger.warning(
            "[sandbox.ipc] background task failed | task_id={} | sequence={} "
            "| operation={} | type={} | error={}",
            proc._runtime_identity,
            sequence,
            diagnostic or "unknown",
            type(exc).__name__,
            exc,
        )

    task.add_done_callback(_finalize)


def _reply_delivery_deadline_at(
    proc: SandboxProcess, request: SandboxSyscallRequest
) -> float:
    """Until when the Host may send the reply to a waiting sandbox: the call's
    own deadline, or no bound for a call without one."""

    del proc
    if request.deadline_at is None:
        return math.inf
    return float(request.deadline_at)


def _handle_code_run_result(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    """Settle the wait of the one CodeRun this result names.

    The result is applied after every call this CodeRun made, so its last
    syscalls are recorded before its end. A call of a CodeRun beside it, such
    as one awaiting a person's answer, does not hold it. A call of this code
    that still waits for an approval stays open and is waited for here no more.
    """

    token = str(msg.get("submission_token"))
    ended = proc._code_run_ends.get(token)
    if ended is not None:
        ended.set()

    async def _resolve() -> None:
        preceding = tuple(proc._code_run_syscalls.get(token, ()))
        future = proc._code_run_futures.get(token)
        try:
            if preceding:
                await asyncio.gather(*preceding, return_exceptions=True)
            uid = msg.get("value_shm_uid")
            value = (
                await anyio.to_thread.run_sync(
                    partial(
                        proc._namespace_ipc_store.consume_python_value,
                        str(uid),
                        expected_purpose=BlobPurpose.FINISH_PAYLOAD,
                        runtime_identity=proc._runtime_identity,
                    )
                )
                if isinstance(uid, str) and uid
                else None
            )
            result = parse_code_run_result(msg, value=value)
        except Exception as error:
            if future is not None and not future.done():
                future.set_exception(error)
            return
        if future is not None and not future.done():
            future.set_result(result)

    task = asyncio.create_task(_resolve())
    sequence = _message_sequence(msg)
    _track_syscall_task(
        proc, task, sequence=sequence, diagnostic=f"code_run_result token={token}"
    )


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
        task = asyncio.create_task(
            handle_syscall(proc, msg, submission=proc._exec_submission)
        )
    own_calls = proc._code_run_syscalls.get(str(msg.get("step_id")))
    if own_calls is not None:
        own_calls.add(task)
    sequence = _message_sequence(msg)
    _track_syscall_task(
        proc,
        task,
        sequence=sequence,
        diagnostic=(
            f"syscall_request sequence={sequence} "
            f"operation_id={msg.get('operation_id')!r}"
        ),
    )


def _handle_syscall_wait_abandoned(
    proc: SandboxProcess, msg: dict[str, object]
) -> None:
    abandoned = proc._abandoned_waits.get(str(msg.get("operation_id")))
    if abandoned is not None:
        abandoned.set()


def _handle_terminal_log(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    proc._pending_terminal_logs.append(msg)


def _handle_shm_created(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    uid = msg.get("uid", "")
    if uid:
        proc.track_sandbox_blob(
            str(uid),
            purpose=(
                msg.get("purpose") if isinstance(msg.get("purpose"), str) else None
            ),
            request_id=(
                msg.get("request_id")
                if isinstance(msg.get("request_id"), str)
                else None
            ),
        )


def _handle_shm_consumed(proc: SandboxProcess, msg: dict[str, Any]) -> None:
    uid = msg.get("uid")
    if not isinstance(uid, str) or not uid:
        raise ValueError(
            "process_ipc._handle_shm_consumed: expected a non-empty uid; "
            f"task_id={proc._runtime_identity!r} actual={uid!r}"
        )
    proc.consume_projected_python_value(uid)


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
        "load_ok",
        "load_error",
        "unload_ok",
        "unload_error",
        "exec_module_ok",
        "exec_module_error",
        "dump_current_task_namespace_ok",
        "dump_current_task_namespace_error",
        "restore_current_task_namespace_ok",
        "restore_current_task_namespace_error",
        "observe_data_plane_namespace_ok",
        "observe_data_plane_namespace_error",
        "prepare_step_runtime_ok",
        "prepare_step_runtime_error",
        "apply_handle_states_ok",
        "apply_handle_states_error",
        "prepare_code_runtime_ok",
        "prepare_code_runtime_error",
        "check_code_ok",
        "check_code_error",
    }
)


_DISPATCH_BY_MESSAGE_TYPE: dict[
    str,
    Callable[[SandboxProcess, dict[str, Any]], None],
] = {
    CODE_RUN_RESULT: _handle_code_run_result,
    "syscall_request": _handle_syscall_request,
    SYSCALL_WAIT_ABANDONED: _handle_syscall_wait_abandoned,
    "terminal_log": _handle_terminal_log,
    "shm_created": _handle_shm_created,
    "shm_consumed": _handle_shm_consumed,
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
        crash = proc.cpu_ceiling_crash(returncode) or crash_type(
            "Sandbox subprocess stopped", returncode=returncode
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


def _require_syscall_deadline(
    msg: dict[str, Any], *, task_id: str, code_run: bool
) -> float | None:
    if code_run and msg.get("deadline_at") is None:
        return None
    raw_deadline = _require_syscall_field(msg, "deadline_at", task_id=task_id)
    if isinstance(raw_deadline, bool) or not isinstance(raw_deadline, (int, float)):
        raise ValueError(
            "process_ipc.handle_syscall: syscall_request field 'deadline_at' must be "
            f"a number; actual={raw_deadline!r} type={type(raw_deadline).__name__} "
            f"operation_id={msg.get('operation_id')!r} task_id={task_id!r}"
        )
    return float(raw_deadline)


def _validated_resolved_file_writes(
    msg: dict[str, Any], *, task_id: str
) -> tuple[CapturedFileWrite, ...]:
    """Validate writes riding this syscall_request early.

    Missing entirely defaults to empty: this field is additive to the
    syscall_request wire shape, so a peer that predates it (or a Step with
    nothing yet eligible to carry) reads as "nothing carried" rather than a
    malformed message. Every entry must already be resolved -- a still-pending
    write is never carried early -- mirroring `_validated_captured_file_writes`'s
    identical check for the once-per-Step `exec_result` flush.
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


async def handle_syscall(
    proc: SandboxProcess,
    msg: dict[str, Any],
    *,
    submission: SandboxSubmission | None = None,
) -> None:
    task_id = proc._runtime_identity
    wire_token = str(_require_syscall_field(msg, "step_id", task_id=task_id))
    running_code = proc._code_run_submissions.get(wire_token)
    if running_code is not None:
        submission = running_code
    elif submission is not None and str(submission.token) != wire_token:
        raise ValueError("Sandbox syscall does not match the Host's active submission")
    code_run_origin = (
        CodeRunOperationOrigin(claim_message_id=MessageId(str(submission.token)))
        if submission is not None
        and submission.kind is SandboxSubmissionKind.CODE_RESOURCE
        else None
    )
    request = SandboxSyscallRequest(
        operation_id=OperationId(
            str(_require_syscall_field(msg, "operation_id", task_id=task_id))
        ),
        step_id=StepId(wire_token),
        code_run_origin=code_run_origin,
        deadline_at=(
            None
            if (
                deadline := _require_syscall_deadline(
                    msg, task_id=task_id, code_run=code_run_origin is not None
                )
            )
            is None
            else OccurredAt(deadline)
        ),
        name=SyscallName(str(_require_syscall_field(msg, "name", task_id=task_id))),
        tool_name=(str(msg["tool_name"]) if msg.get("tool_name") else None),
        invocation_key=(
            str(msg["invocation_key"]) if msg.get("invocation_key") else None
        ),
        tool_effect=(
            ToolEffect(str(msg["tool_effect"])) if msg.get("tool_effect") else None
        ),
        arguments=msg.get("arguments", {}),
        based_on=tuple(msg.get("based_on") or ()),
    )
    resolved_writes = _validated_resolved_file_writes(msg, task_id=task_id)
    if resolved_writes and proc._on_syscall is not None:
        # Rides this same incoming message: no separate ZMQ round trip, and no
        # new kernel command -- lands through the identical machinery a live
        # syscall's own request/execution-started/success facts already use
        # Ordered before the syscall below is even dispatched, so
        # a write that resolved earlier in the sandbox's own operation-id
        # sequence also commits earlier in the Host's log.
        await proc._on_syscall.record_resolved_writes(
            step_id=request.step_id,
            deadline_at=request.deadline_at,
            writes=resolved_writes,
        )
    if msg.get("source_reads") is not None and proc._on_syscall is not None:
        # The call rests on sources: what this code read of them is recorded
        # before the call itself, so the Host compares against it.
        await proc._on_syscall.record_source_reads(
            step_id=request.step_id,
            captured=CapturedSourceReads.model_validate(msg["source_reads"]),
        )
    trace_context: str | None = msg.get("trace_context")

    logger.debug(
        "[sandbox.syscall] operation_id={} name={!r}",
        request.operation_id,
        request.name,
    )
    proc._pending_operation_ids.add(str(request.operation_id))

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
                        nullcontext() if code_end is None else bind_code_end(code_end),
                    ):
                        reply = await proc._on_syscall(request)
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
        projected_reply = await proc.project_syscall_reply(request, reply)
        result_msg = projected_reply.model_dump(mode="json")
        result_msg["type"] = "syscall_result"
        delivery_deadline_at = _reply_delivery_deadline_at(proc, request)
        remaining = max(0.0, delivery_deadline_at - time.time())
        await send(
            proc,
            _normalize_syscall_result_message(result_msg),
            deadline=LocalDeadline(anyio.current_time() + remaining),
        )
        logger.debug(
            "[sandbox.syscall] operation_id={} result sent", request.operation_id
        )
        if step_abort is not None:
            if str(request.step_id) in proc._code_run_futures:
                await proc.abort_code(str(request.step_id), step_abort)
            else:
                proc.abort_current_step(step_abort)
    finally:
        proc._pending_operation_ids.discard(str(request.operation_id))
        proc._abandoned_waits.pop(str(request.operation_id), None)


def _authorization_still_open(request: SandboxSyscallRequest) -> SyscallError:
    """What code that is ending reads of a call that goes on waiting without it."""

    return SyscallError(
        category=SyscallErrorCategory.POLICY,
        code=SyscallErrorCode("authorization_wait_left_open"),
        developer=DeveloperDiagnostic(
            summary="The code ended; its call still waits for an approval"
        ),
        agent_sentence=stated_text_sentence(
            None,
            "its code ended before a decision, and an approval still continues it",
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


def _invoked_name_at_line(
    tool_calls: tuple[ToolCallRecord, ...],
    failed_line: int | None,
) -> str | None:
    """The qualified Tool/Handle-method name a failing Agent code line called.

    REJECTION-CONTRACT-001/002's identity source: matches `failed_line`
    against each already-tracked call's own `source_line` -- the same
    attribution `me.mailbox`/Code History already reads, not a new inference.
    Prefers a call this Step's own record marks failed; when none is marked
    failed but exactly one call is attributed to that line, uses it (a
    failure whose report predates the call's own outcome commit). Two or more
    candidates, or zero, yields `None` rather than guessing -- an ordinary
    Python bug that names no tracked call is the common `None` case.
    """

    if failed_line is None:
        return None
    at_line = tuple(call for call in tool_calls if call.source_line == failed_line)
    failed_at_line = tuple(call for call in at_line if call.error is not None)
    candidates = failed_at_line or at_line
    if len(candidates) != 1:
        return None
    return candidates[0].tool_name


async def send(
    proc: SandboxProcess,
    msg: dict[str, Any],
    *,
    deadline: LocalDeadline,
) -> None:
    async with proc._write_lock:
        if getattr(proc, "_closing", False) and msg.get("type") == "syscall_result":
            logger.debug(
                "[sandbox.syscall] dropping late result during close | task_id={} | operation_id={}",
                proc._runtime_identity,
                msg.get("operation_id"),
            )
            return
        if (
            msg.get("type") == "syscall_result"
            and getattr(proc._hub, "_router", object()) is None
        ):
            logger.debug(
                "[sandbox.syscall] dropping late result after IPC shutdown | task_id={} | operation_id={}",
                proc._runtime_identity,
                msg.get("operation_id"),
            )
            return
        await proc._hub.send_to(proc._runtime_identity, msg, deadline=deadline)
