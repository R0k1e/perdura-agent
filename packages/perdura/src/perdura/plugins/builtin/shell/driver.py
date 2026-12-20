"""Shell — handle-based bash execution inside the sandbox.

# Session and Invocation handles for shell execution
#
# Design:
#   Every shell session is explicit: shell.new_session() → ShellSessionHandle.
#   No primary session exists at bootstrap — the agent controls all session lifecycles.
#
#   shell.new_session() → ShellSessionHandle
#     Persistent bash session (stateful cwd/env).  Agent controls lifecycle.
#     Supports async context manager for automatic close.
#
#   session.spawn(cmd) → ShellInvocationHandle
#     Background command; inherits session's current cwd via /proc/{pid}/cwd.
#
#   invocation.get() → plain dict with {'exit_code', 'stdout', 'stderr', ...}
#     Read the mapping result after the matching handle.ready mailbox notice;
#     use keys, not object attributes.
#     invocation.done / invocation.status for non-blocking status introspection.
#
# Recorded-operation idempotency:
#   spawn():            1 named kernel operation (validation only).
#   invocation.get():   1 named kernel operation (get_record + result).
# Handle design:
#   ShellSessionHandle and ShellInvocationHandle are pure Pydantic value objects (BaseHandle subclasses).
#   No _ctx / _fd / _proc / _shell_ref fields.  Context is obtained at call time
#   via get_sandbox_ctx(); fds are looked up / registered via sandbox_ctx helpers.
#   This makes both handles fully cloudpickle-safe across TaskNamespaceSnapshot round-trips.
"""

import asyncio
import collections
import os
import shlex
import subprocess
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, ClassVar, NamedTuple, Protocol, runtime_checkable

from anyio import CancelScope
from loguru import logger
from perdura.abi.execution.agent_failure import (
    CallOutcome,
    OperationRefused,
    call_failure_sentence,
    call_label,
    call_outcome_sentence,
    validate_tool_arguments,
)
from perdura.abi.execution.context import (
    FilesystemDirectoryPort,
    FilesystemTargetPort,
    StepKernelCtx,
)
from perdura.abi.execution.current_context import get_sandbox_ctx
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.expected_failure import expected_syscall_error
from perdura.abi.execution.filesystem_plan import ExecutionFilesystemPlan
from perdura.abi.execution.held_grant import HeldObservation, grant_held_resource
from perdura.abi.execution.network import (
    NetworkEgressPort,
    TaskSessionControlledEgressRoute,
)
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.process_environment import require_caller_environment_names
from perdura.abi.execution.run_owned_operations import (
    RunOwnedOperationPort,
    require_run_owned_operations,
)
from perdura.abi.execution.sandbox import (
    ISandboxCtx,
    SandboxProfile,
    private_home_read_crosses,
    sandbox_profile_allows,
    sandbox_profile_excludes_path,
    sandbox_profile_write_veto,
    task_upper_entry,
)
from perdura.abi.execution.sandbox_policy import (
    command_runs_any_code,
    inline_program,
    secret_stdin_digest,
    stdin_digest,
)
from perdura.abi.execution.syscall import (
    EventOperationOrigin,
    OperationFailed,
    OperationOutcome,
    OperationPhase,
    OperationRecord,
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
    SyscallResult,
    operation_status_label,
)
from perdura.abi.execution.syscall_budget import SyscallCeiling
from perdura.abi.execution.task_environment import (
    CapturedTaskDotenv,
    PreparedTaskEnvironmentPort,
)
from perdura.abi.execution.verified_route import RefusalKind
from perdura.abi.execution.workdir import FileAccess
from perdura.abi.json import JsonObject, JsonValue, is_string_object_dict
from perdura.abi.notice.message import MessageAuthority
from perdura.abi.plugin.capability import AccessScope
from perdura.abi.plugin.host_ports import (
    KernelOperationRegistration,
    KernelPreparationBinding,
    PreparedEffect,
    PreparedEffectPort,
    kernel_op,
)
from perdura.abi.plugin.permission import (
    CommandAction,
    CommandOperation,
    CommandRunsAs,
    CommandScript,
    CommandScriptSource,
    FilesystemRefusalAliases,
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.resource_driver import (
    FDResource,
    HeldResource,
    ResourceDriver,
)
from perdura.abi.plugin.secret_boundary import (
    ResolvedSecretArguments,
    bound_secret_arguments,
    boundary_credentials,
    filled_arguments,
)
from perdura.abi.plugin.security import (
    OpaqueSecretRef,
    SecretMaskedError,
    contains_secret_reference,
    reject_secret_placeholders,
    secret_mask,
)
from perdura.abi.plugin.shell_denial import (
    SHELL_BOUNDARY_DENIED,
    ShellBoundaryDenialDetails,
    shell_boundary_denial,
    shell_command_result,
)
from perdura.abi.plugin.shell_runtime import (
    BoundedShellCapture,
    ContextShellLaunchOwner,
    ObservedShellInvocation,
    OneShotShellProcessPort,
    OpenOneShotShellProcessPort,
    OpenPersistentShellSessionPort,
    PersistentShellPort,
    ShellBoundaryViolationDetector,
    ShellCancelOutcome,
    ShellExecutionEnvironmentPort,
    ShellInvocationPort,
    ShellLaunchContext,
    ShellLaunchOwner,
    ShellReceiverReleaseUncertain,
    ShellReleaseFence,
    ShellRunningAs,
    StepShellLaunchOwner,
    SubscriptionShellOutcome,
)
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.abi.tool.async_result import (
    read_async_result,
    result_state_for_operation_outcome,
)
from perdura.abi.tool.availability import WORKERS_ONLY
from perdura.abi.tool.definition import (
    Tool,
    ToolCallKind,
    ToolCallOutcome,
    ToolReturnKind,
    tool_contract,
)
from perdura.abi.tool.gist import cut, digest_outcome, first_items, tail_digest
from perdura.abi.tool.handle import (
    BaseHandle,
    CancellableMixin,
    HandleTool,
    SessionHandle,
)
from perdura.abi.tool.handle_ready import (
    HandleCompletion,
    HandleCompletionWithError,
    HandleCompletionWithResult,
    HandleIdentityKind,
    HandleOperationSubmission,
    ShellInvocationExecutionBoundary,
    ShellInvocationExecutionKind,
    ShellInvocationIdentity,
)
from perdura.abi.tool.handle_status import ResultState, SessionState
from perdura.abi.tool.observe import agent_observe
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.resource_closed import ResourceClosed
from perdura.abi.tool.results import (
    KernelError,
    ShellOutput,
    ShellResult,
)
from perdura.abi.tool.shell_arguments import (
    DEFAULT_SHELL_TIMEOUT_SECONDS,
    SHELL_SPAWN_COMMAND_HINT,
    SHELL_SPAWN_PARAMETERS,
    SHELL_SPAWN_SECRET_INPUTS,
    ShellSpawnArguments,
    bind_shell_spawn,
)
from perdura.abi.tool.specification import (
    AsyncResultProtocol,
    CallableExecutionKind,
    CallableExecutionSpec,
    CancellableProtocol,
    HandleDisclosureTier,
    HandleMethodExecutorKind,
    HandleProjectionSource,
    HandleProjectionSpec,
    HandleScalarProjection,
    HandleSpec,
    HandleStateSpec,
    HistoricalProtocol,
    ObservableProtocol,
    SessionProtocol,
    ToolEffect,
    ToolGist,
    ToolTier,
    handle_method_contract,
)
from perdura.plugins.builtin.shell.output import (
    OUTPUT_ORDER_KEY,
    committed_order,
    ordered_lines,
    recorded_order,
    redacted_output,
)
from perdura.plugins.tool.handle_completion_tasks import (
    CompletionSettlement,
    HandleCompletionTasks,
    HandleOperationCancelled,
    await_operation_outcome,
    this_completion_was_cancelled,
)
from perdura.primitive.identities import ContextId, RunId, SecretName
from perdura.primitive.text import Keep, fold_text, whole_at
from perdura.primitive.text_redaction import redact_exact_object, redact_exact_text
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter
from returns.result import Failure

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)
# Max characters returned per stream by observe(); bounds the live-output tail.
_OBSERVE_TAIL_CHARS = 4000

# The sentence of spawn's description that waits on a WorkItem.
SPAWN_WORK_ITEM_WAIT = (
    "The returned handle can be awaited directly via await item.wait(handle). "
)
# How many records either history() returns when the call names no limit: its
# most recent ones. The signatures, the kernel operations and the descriptions
# all read it.
_HISTORY_DEFAULT_LIMIT = 50

# What an Agent does about a command whose duration it may not know; one text
# for the three Shell entries that take a timeout.
# The clause of a result read that promises its readiness wakes the Task,
# which only the work lifecycle's event wakes keep.
READ_AGAIN_ON_WAKE = "; read it again on the Step its handle.ready item wakes"
SPAWN_TIMEOUT_GUIDANCE = (
    "Give the command a finite timeout when you can estimate how long it takes; "
    "when you cannot, wait with await item.wait(handle, timeout=seconds) and, "
    "when that wait wakes without the result, read await handle.observe() to judge "
    "whether the command is making progress. "
)

# Replacement token substituted for any injected plaintext secret value that a
# command echoes into stdout/stderr before the output returns to the agent.
# Best-effort, not cryptographic: an agent that deliberately re-encodes the value
# (e.g. base64, per-character) can defeat this masking. Process isolation (host
# subprocess vs. agent sandbox) is the primary invisibility floor; this masks the
# accidental echo path on top of it.
_REDACTED_OUTPUT_MARK = "[redacted-secret]"


def _normalize_invocation_timeout(
    timeout: int | None,
    *,
    operation: str,
) -> int | None:
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise ValueError(
            f"{operation}: timeout must be a positive integer or null; "
            f"timeout={timeout!r}"
        )
    return timeout


# Each stream's share of the one sentence a timed-out invocation states; the
# whole of what was produced is in the error's details.
_TIMED_OUT_TAIL_CHARS = 1000
_OBSERVE_WHERE = whole_at("history()")
_TIMED_OUT_WHERE = whole_at("the error's details")


def _stream_text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value if isinstance(value, str) else ""


def _shell_call_label(
    identity: ShellInvocationIdentity, injected_secrets: frozenset[str]
) -> str:
    """`shell.spawn(command=[...])` with this invocation's injected secrets masked."""

    masked = redact_exact_object(
        list(identity.command), _injected_secret_replacements(injected_secrets)
    )
    return call_label("shell.spawn", {"command": masked}) or "shell.spawn"


def shell_invocation_timed_out(
    error: BaseException,
    *,
    call: str,
    invocation_id: str,
    timeout_seconds: float | None,
    injected_secrets: frozenset[str],
) -> SyscallError:
    """The failure a timed-out invocation settles on: its bound and its output.

    The streams carry the keys a completed invocation's result uses, redacted
    as that result is.
    """

    bound = getattr(error, "timeout", None)
    applied = bound if isinstance(bound, int | float) else timeout_seconds
    still_running = bool(getattr(error, "still_running", False))
    replacements = _injected_secret_replacements(injected_secrets)
    stdout = redact_exact_text(
        _stream_text(getattr(error, "output", None)), replacements
    )
    stderr = redact_exact_text(
        _stream_text(getattr(error, "stderr", None)), replacements
    )
    after = "" if applied is None else f" after {applied:g} seconds"
    if still_running:
        lines = [
            call_outcome_sentence(
                call, CallOutcome.OUTCOME_UNKNOWN, f"it did not finish{after}"
            ),
            "The command is a builtin or shell function running inside the "
            "session's own bash and was not stopped. The session stays busy "
            "until it returns; session.close() ends it.",
        ]
    else:
        lines = [
            call_outcome_sentence(
                call,
                CallOutcome.OUTCOME_UNKNOWN,
                f"it did not finish and was stopped{after}",
            )
        ]
    if stdout:
        lines.append(
            "stdout so far:\n"
            + fold_text(
                stdout,
                limit=_TIMED_OUT_TAIL_CHARS,
                keep=Keep.END,
                where=_TIMED_OUT_WHERE,
            ).text
        )
    if stderr:
        lines.append(
            "stderr so far:\n"
            + fold_text(
                stderr,
                limit=_TIMED_OUT_TAIL_CHARS,
                keep=Keep.END,
                where=_TIMED_OUT_WHERE,
            ).text
        )
    return expected_syscall_error(
        "\n".join(lines),
        category=SyscallErrorCategory.TIMEOUT,
        code=SyscallErrorCode("shell_invocation_timed_out"),
        summary=f"Shell invocation {invocation_id!r} timed out",
        details={
            "invocation_id": invocation_id,
            "timeout_seconds": applied,
            "stdout": stdout,
            "stderr": stderr,
            "still_running": still_running,
        },
    )


def _all_output_records(output: ShellOutput) -> "list[ShellOutputRecord]":
    return [
        ShellOutputRecord(
            sequence=sequence,
            stream=stream.value,
            text=text,
            timestamp=arrived,
        )
        for sequence, (stream, text, arrived) in enumerate(ordered_lines(output))
    ]


def _history_window[T](records: list[T], limit: int) -> tuple[list[T], int]:
    kept = records[-limit:]
    return kept, len(records) - len(kept)


def _history_payload(records: Sequence[BaseModel], *, limit: int) -> dict[str, object]:
    kept, not_listed = _history_window(list(records), limit)
    payload: dict[str, object] = {
        "items": [item.model_dump(mode="json") for item in kept]
    }
    if not_listed:
        payload["records_not_listed"] = not_listed
    return payload


def _history_items(result: object, *, location: str) -> tuple[list[object], int]:
    if not is_string_object_dict(result) or "items" not in result:
        raise RuntimeError(
            f"{location}: expected a history window; "
            f"value_type={type(result).__name__!r}"
        )
    items = result["items"]
    if not isinstance(items, list):
        raise RuntimeError(
            f"{location}: expected a list of records; "
            f"items_type={type(items).__name__!r}"
        )
    raw = result.get("records_not_listed", 0)
    if not isinstance(raw, int) or raw < 0:
        raise RuntimeError(
            f"{location}: records_not_listed must be a non-negative int; actual={raw!r}"
        )
    return list(items), raw


def _injected_secret_replacements(
    injected_values: frozenset[str],
) -> tuple[tuple[str, str], ...]:
    return tuple(
        (value, _REDACTED_OUTPUT_MARK)
        for value in sorted(injected_values, key=len, reverse=True)
        if value
    )


def _validated_json_object(result: object, *, op_name: str) -> JsonObject:
    if not isinstance(result, dict):
        raise RuntimeError(f"{op_name}: expected dict data")
    return _JSON_OBJECT_ADAPTER.validate_python(dict(result))


# What a pending observation says about where its command is.
_RUNNING_NOTES: Mapping[ShellRunningAs, str] = {
    ShellRunningAs.NOT_STARTED: (
        "the command has not started; its timeout has not begun to count"
    ),
    ShellRunningAs.PROCESS_GROUP: (
        "the command is running as a process group of its own; its timeout or "
        "cancel() ends it alone"
    ),
    ShellRunningAs.SESSION_SHELL: (
        "the command is a builtin or shell function running inside the "
        "session's own bash; its timeout settles this Handle without stopping "
        "it and cancel() cannot end it; it ends when it returns or when the "
        "session is closed"
    ),
}


class ShellCommandBlocked(KernelError):
    """Command matched a blocklist rule, or a refused form, and was rejected.

    Expected: the Agent is told which rule matched and that the command did
    not run, so it changes its approach or tells the user.
    """

    def __init__(self, *, rule: str | None = None, instead: str | None = None) -> None:
        self.rule = rule
        self.instead = instead
        super().__init__(
            f"command blocked by Shell blocklist: rule={rule!r}"
            if instead is None
            else instead
        )

    @property
    def agent_sentence(self) -> str:
        if self.instead is not None:
            return f"This command did not run. {self.instead}."
        return (
            f"This command matches the Shell blocklist rule {self.rule!r} and did "
            "not run. Change the approach, or tell the user it needs this command."
        )


class ShellRateLimitExceeded(KernelError):
    """Shell session exceeded its configured sliding-window rate limit.

    Expected: the Agent is told the limit and to wait, because a retry inside
    the window is refused the same way.
    """

    def __init__(self, *, rate: int, window: float) -> None:
        self.rate = rate
        self.window = window
        super().__init__(f"shell rate limit: {rate} calls/{window}s")

    @property
    def agent_sentence(self) -> str:
        return (
            f"This session already ran {self.rate} commands in the last "
            f"{self.window:g} seconds, its rate limit, so this one did not run. "
            "It runs once the window has room."
        )


def _matched_blocklist_rule(
    command: tuple[str, ...], blocklist: list[str]
) -> str | None:
    display = _argv_display(command).lower()
    return next((pattern for pattern in blocklist if pattern in display), None)


class ShellInvocationRunsInSessionShell(KernelError):
    """Cancel was asked of a command that only its session can end.

    A builtin or shell function runs inside the session's own bash and has no
    process group, so nothing can end it and leave the session standing.
    """

    @property
    def agent_sentence(self) -> str:
        return (
            "This command is a shell builtin or function running inside the "
            "session's own bash, so it cannot be ended on its own. It is still "
            "running, and the session and the commands queued behind it are "
            "untouched. session.close() ends it together with the session and "
            "everything queued in it."
        )


class ShellOutputOrderNotRecorded(KernelError):
    """An invocation's result holds no arrival order for its output lines."""

    @property
    def agent_sentence(self) -> str:
        return (
            "This invocation's result was recorded without the order its "
            "output lines arrived in. Read its stdout and stderr with await invocation.get()."
        )


def _argv_display(command: tuple[str, ...]) -> str:
    return " ".join(shlex.quote(part) for part in command)


def _merge_network_refusals(
    data: dict[str, object],
    network: tuple[PermissionRefusal, ...],
) -> dict[str, object]:
    """Expose the authority's exact refusal/card pairs without reopening them."""
    existing = TypeAdapter(tuple[PermissionRefusal, ...]).validate_python(
        data.get("permission_refusals") or ()
    )
    if not existing and not network:
        return data
    merged = {refusal.model_dump_json(): refusal for refusal in (*existing, *network)}
    return {
        **data,
        "permission_refusals": [
            refusal.model_dump(mode="json") for refusal in merged.values()
        ],
    }


class ShellBoundaryDenied(OperationFailed):
    """A failed shell invocation retains output and canonical refusal evidence.

    Reading a failure never creates a request. Its permission_refusals retain
    the exact cards already created by live authorization.
    """

    def __init__(self, error: SyscallError) -> None:
        super().__init__(error)
        details = ShellBoundaryDenialDetails.model_validate(error.details)
        self.permission_refusals = details.permission_refusals
        self.exit_code = details.exit_code
        self.stdout = details.stdout
        self.stderr = details.stderr
        self.denied_path = details.denied_path
        self.writable_roots = details.writable_roots
        self.refusal_kind = details.refusal_kind
        self.route = details.route

    @property
    def agent_sentence(self) -> str:
        return self.error.agent_sentence


class ShellInvocationObservation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: str
    outcome: str | None = None
    exit_code: int | None = None
    running_as: str | None = None
    stdout_tail: str | None = None
    stderr_tail: str | None = None
    note: str | None = None


class ShellOutputRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sequence: int
    stream: str
    text: str
    timestamp: float


class ShellSessionInvocationSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    invocation_id: str
    command: tuple[str, ...]
    status: str
    exit_code: int | None = None


# ── ShellInvocationHandle — background command handle ─────────────────────────────────────


_HISTORY_TEXT_CHARS = 120
_HISTORY_ARGUMENT_CHARS = 80


def _observation_digest(observation: dict[str, object]) -> object:
    """``{status, stdout, stderr}`` with each tail the observation carries as its size and tail."""

    observed = ShellInvocationObservation.model_validate(observation)
    digest: dict[str, object] = {
        "status": observed.status,
        "stdout": tail_digest(observed.stdout_tail or ""),
        "stderr": tail_digest(observed.stderr_tail or ""),
    }
    if observed.outcome:
        digest["outcome"] = observed.outcome
    if observed.exit_code is not None:
        digest["exit_code"] = observed.exit_code
    if observed.running_as:
        digest["running_as"] = observed.running_as
    if observed.note:
        digest["note"] = observed.note
    return digest


def _output_history_digest(
    records: list[JsonObject], *, records_not_listed: int = 0
) -> object:
    """``{items, last}`` of one invocation's recorded output lines."""

    digest: dict[str, object] = {"items": len(records)}
    if records:
        last = ShellOutputRecord.model_validate(records[-1])
        digest["last"] = {
            "stream": last.stream,
            "text": cut(last.text, _HISTORY_TEXT_CHARS),
        }
    if records_not_listed:
        digest["records_not_listed"] = records_not_listed
    return digest


def _invocation_history_digest(
    summaries: list[JsonObject], *, records_not_listed: int = 0
) -> object:
    """``{items, last}`` of one session's invocations."""

    digest: dict[str, object] = {"items": len(summaries)}
    if summaries:
        last = ShellSessionInvocationSummary.model_validate(summaries[-1])
        digest["last"] = {
            "command": [
                cut(argument, _HISTORY_ARGUMENT_CHARS)
                for argument in first_items(last.command)
            ],
            "status": last.status,
            "exit_code": last.exit_code,
        }
    if records_not_listed:
        digest["records_not_listed"] = records_not_listed
    return digest


@builtin_handle
class ShellInvocationHandle(CancellableMixin, BaseHandle):
    """Handle to a background shell command.

    Pure Pydantic value object.  No _proc / _shell_ref fields — the kernel-side
    process is managed by ShellDriver.  Context is obtained at call time via
    get_sandbox_ctx(); the handle carries the live session fd.

    Call shell_invocation.get() only after the matching handle.ready mailbox
    notice; use shell_invocation.observe() for non-blocking status checks while
    the invocation is running.
    """

    operation_id: OperationId = Field(frozen=True)
    invocation_id: str = Field(frozen=True)
    command: tuple[str, ...] = ()
    session_id: str = Field(default="", frozen=True)
    execution_kind: str = Field(default="persistent_session", frozen=True)
    execution_boundary: str = Field(default="task_sandbox", frozen=True)
    exit_code: int | None = None
    contract: ClassVar[HandleSpec] = HandleSpec(
        native_identity_kind=HandleIdentityKind.SHELL_INVOCATION,
        handle_type="ShellInvocationHandle",
        catalog_signed_methods=("get",),
        tier=HandleDisclosureTier.CHAIN,
        description="Observe, cancel, and await one shell invocation.",
        visible_prefix="shell.invocation",
        resource_type="shell",
        identity_fields=(
            "operation_id",
            "invocation_id",
            "session_id",
            "execution_kind",
            "execution_boundary",
        ),
        protocols=(
            AsyncResultProtocol(
                method=handle_method_contract(
                    "get",
                    description=(
                        "Read the settled command result as a dict: result['exit_code'], result['stdout'], result['stderr']; it has no returncode attribute. Read exit_code and stderr before interpreting empty stdout. get() waits up to 5 seconds, then raises HandleNotReady; it never polls.\n\nThe exit status decides the outcome. A command that exits 0 returns normally; when the sandbox refused something along the way, result['refusals'] lists what, one sentence each. A command that exits non-zero also returns normally, unless the sandbox refused it a permission: then get() raises ShellBoundaryDenied, an OperationFailed that keeps its output and permission_refusals."
                        + f" Read the result when it is delivered{READ_AGAIN_ON_WAKE}."
                    ),
                    signature=(
                        'async def get() -> {"exit_code": int | None, '
                        '"stdout": str, "stderr": str, "refusals"?: list[str]}'
                    ),
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"operation.result.read"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
                result_authority=MessageAuthority.RUNTIME,
            ),
            CancellableProtocol(
                operation="shell.invocation_cancel",
                method=handle_method_contract(
                    "cancel",
                    description=(
                        "End this invocation alone and leave everything else as "
                        "it is: an invocation that has not started never runs, "
                        "and a running command's whole process group is killed "
                        "before this returns, while its session, the session's "
                        "state and the invocations queued behind it carry on. A "
                        "builtin or shell function running inside the session's "
                        "own bash has no process group and cannot be ended "
                        "alone: cancel raises OperationFailed, the command keeps "
                        "running, and await session.close() is what ends it."
                    ),
                    signature="async def cancel() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"shell.invocation_cancel"}),
                    effect=ToolEffect.MUTATE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
            ObservableProtocol(
                operation="shell.invocation_observe",
                method=handle_method_contract(
                    "observe",
                    description=(
                        "Read what this command has written so far, stdout "
                        "and stderr both and the line still being written "
                        "included; running_as says whether it has started and "
                        "whether it can be ended alone. Observing never consumes "
                        "the terminal result, which is still read with await invocation.get(). "
                        "stdout_tail and stderr_tail are the end of each stream; "
                        "a longer stream begins with the line that counts what "
                        "came before it."
                    ),
                    signature="async def observe() -> ShellInvocationObservationDict",
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.DIGEST,
                    kernel_ops=frozenset({"shell.invocation_observe"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
            HistoricalProtocol(
                operation="shell.invocation_history",
                method=handle_method_contract(
                    "history",
                    description=(
                        "Read this invocation's last `limit` output lines, "
                        f"{_HISTORY_DEFAULT_LIMIT} by default; a larger limit "
                        "returns earlier ones and the row counts "
                        "records_not_listed when limit left earlier records out."
                    ),
                    signature=(
                        "async def history(*, limit: int = "
                        f"{_HISTORY_DEFAULT_LIMIT}) -> list[ShellOutputDict]"
                    ),
                    executor_kind=HandleMethodExecutorKind.PYTHON_HANDLER,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.DIGEST,
                    kernel_ops=frozenset({"shell.invocation_history"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="command",
                        source=HandleProjectionSource.DETAILS_ONLY,
                        clip=120,
                        type_text="list[str]",
                    ),
                )
            ),
        ),
    )

    @classmethod
    def result_value(cls, committed: object) -> dict[str, object]:
        if not isinstance(committed, Mapping):
            raise TypeError(
                "ShellInvocationHandle.result_value: committed result is not a "
                f"mapping; value_type={type(committed).__qualname__!r}"
            )
        # The arrival order and boundary evidence a result keeps are what
        # history() and a subscription's card read; get() returns the
        # command's outcome and what was refused along the way.
        outcome = {str(key): value for key, value in committed.items()}
        return shell_command_result(outcome).model_dump(
            mode="json", exclude_defaults=True
        )

    class get(HandleTool):
        """Return the terminal command result, or raise the boundary's refusal.

        A command that exited 0 returns, with what the boundary refused along
        the way in ``refusals``. One that met a refusal and exited otherwise
        raises ``ShellBoundaryDenied``, whose fields retain its output and
        canonical permission refusals. This read creates no approval request.
        """

        async def __call__(self) -> dict[str, object]:
            invocation = self._handle
            if not isinstance(invocation, ShellInvocationHandle):
                raise TypeError("ShellInvocationHandle.get called on wrong handle type")
            try:
                committed = await read_async_result(
                    invocation,
                    operation_id=str(invocation.operation_id),
                )
            except OperationFailed as failure:
                if failure.error.code == SHELL_BOUNDARY_DENIED:
                    raise ShellBoundaryDenied(failure.error) from failure
                raise
            return ShellInvocationHandle.result_value(committed)

    class observe(HandleTool):
        """Observe the running command's partial stdout/stderr stream.

        Thin shell over the ``shell.invocation_observe`` kernel op: non-blocking and
        non-consuming, so it can be called repeatedly while the command runs.
        The terminal result is still read with get().
        """

        async def __call__(self) -> ToolCallOutcome[dict[str, object]]:
            invocation = self._handle
            if not isinstance(invocation, ShellInvocationHandle):
                raise TypeError(
                    "ShellInvocationHandle.observe called on wrong handle type"
                )
            result = await agent_observe(
                invocation,
                kernel_op="shell.invocation_observe",
                payload={
                    "operation_id": str(invocation.operation_id),
                    "session_id": invocation.session_id,
                    "invocation_id": invocation.invocation_id,
                },
            )
            return digest_outcome(
                ShellInvocationObservation.model_validate(result).model_dump(
                    mode="json"
                ),
                _observation_digest,
            )

    class history(HandleTool):
        async def __call__(
            self, *, limit: int = _HISTORY_DEFAULT_LIMIT
        ) -> ToolCallOutcome[list[JsonObject]]:
            handle = self._handle
            if not isinstance(handle, ShellInvocationHandle):
                raise TypeError(
                    "ShellInvocationHandle.history called on wrong handle type"
                )
            result = await get_sandbox_ctx().sys_call(
                "shell.invocation_history",
                {
                    "operation_id": str(handle.operation_id),
                    "session_id": handle.session_id,
                    "invocation_id": handle.invocation_id,
                    "limit": limit,
                },
            )
            items, not_listed = _history_items(
                result, location="ShellInvocationHandle.history"
            )
            records = [
                ShellOutputRecord.model_validate(item).model_dump(mode="json")
                for item in items
            ]
            return digest_outcome(
                records,
                lambda dumped: _output_history_digest(
                    dumped, records_not_listed=not_listed
                ),
            )


# ── ShellSessionHandle — persistent bash session handle ────────────────────────────


@builtin_handle
class ShellSessionHandle(SessionHandle):
    """Handle to a persistent bash session (stateful cwd / env / installed packages).

    Pure Pydantic value object.  No _ctx / _fd / _shell / _open_lock fields.
    Context is obtained at call time via get_sandbox_ctx(); the fd is looked up

    Created by shell.new_session(). Agent controls lifecycle explicitly.
    Supports async context manager for automatic close.

    Session state (cwd, env vars set via export, installed packages) persists
    across spawned commands within the same session.  Sessions are independent of each
    other — separate bash subprocesses with separate state.
    """

    session_id: str = Field(frozen=True)
    workdir: str = ""
    rate: int = 0
    window: float = 60.0
    contract: ClassVar[HandleSpec] = HandleSpec(
        handle_type="ShellSessionHandle",
        catalog_signed_methods=("spawn",),
        availability=WORKERS_ONLY,
        tier=HandleDisclosureTier.RESIDENT,
        description="Spawn commands and inspect history in one shell session.",
        visible_prefix="shell.session",
        resource_type="shell",
        identity_fields=("session_id",),
        protocols=(
            SessionProtocol(
                close_operation="shell.close",
                method=handle_method_contract(
                    "close",
                    description=(
                        "Close this shell session: its bash, the command it is "
                        "running and every invocation still queued in it end "
                        "with it, and the session cannot be used again."
                    ),
                    signature="async def close() -> ControlStatusDict",
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.VALUE,
                    kernel_ops=frozenset({"shell.close"}),
                    effect=ToolEffect.MUTATE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
            HistoricalProtocol(
                operation="shell.session_history",
                method=handle_method_contract(
                    "history",
                    description=(
                        "Read this session's last `limit` invocations, "
                        f"{_HISTORY_DEFAULT_LIMIT} by default; a larger limit "
                        "returns earlier ones and the row counts "
                        "records_not_listed when limit left earlier records out."
                    ),
                    signature=(
                        "async def history(*, limit: int = "
                        f"{_HISTORY_DEFAULT_LIMIT}) -> "
                        "list[ShellSessionInvocationSummaryDict]"
                    ),
                    executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                    return_kind=ToolReturnKind.VALUE,
                    gist=ToolGist.DIGEST,
                    kernel_ops=frozenset({"shell.session_history"}),
                    effect=ToolEffect.OBSERVE,
                    result_authority=MessageAuthority.RUNTIME,
                ),
            ),
        ),
        custom_methods=(
            handle_method_contract(
                "spawn",
                description="Start a background command that executes argv "
                "literally, with no shell expansion, in this session's bash, "
                "and return the invocation Handle immediately, "
                "pending until its own handle.ready mailbox notice, which "
                "delivers the command's outcome as that Handle's result whether "
                "or not the Handle was kept. An executable, and any command "
                "given env or input, runs as a process group of its own: "
                "timeout counts from when it starts running, and its expiry "
                "ends only this invocation, leaving the session and the "
                "commands queued behind it untouched, while timeout=None runs "
                "it with no deadline. A builtin or shell function (cd, export, "
                "source) given neither runs inside the session's own bash so "
                "that it can change the session, and has no process group: "
                "its timeout settles this Handle as timed out without stopping "
                "the command or closing the session; the cancel method still refuses it; "
                "it ends when it returns or when the session is closed. After "
                "set -e or set -u, a failure inside a sourced script, eval or "
                "function ends that bash and so the session; any other failing "
                "command only reports its exit code. A "
                "multi-line script is input='''...'''. Delimit an embedded "
                "script with the triple quote its text does not contain.\n"
                "\n"
                f"{SPAWN_WORK_ITEM_WAIT}{SPAWN_TIMEOUT_GUIDANCE}Use ['bash', '-lc', "
                "'printf hello'] only when shell syntax is required. "
                "env sets subprocess environment variables; each value is either a "
                "plain string or an opaque secret reference. input feeds the "
                "subprocess stdin the same way, as either a literal string (e.g. a "
                "multi-line script body, delivered with zero shell quoting) or an "
                "opaque secret reference. Perdura resolves any reference and "
                "injects the value into the subprocess environment or stdin, never "
                "onto argv, and masks the value if the command echoes it back.",
                signature=(
                    f"async def spawn({SHELL_SPAWN_PARAMETERS}) -> ShellInvocationHandle"
                ),
                executor_kind=HandleMethodExecutorKind.KERNEL_CALL,
                return_kind=ToolReturnKind.ASYNC_HANDLE,
                gist=ToolGist.VALUE,
                return_handle_type="ShellInvocationHandle",
                kernel_ops=frozenset({"shell.spawn"}),
                effect=ToolEffect.MUTATE,
                result_authority=MessageAuthority.RUNTIME,
                secret_inputs=SHELL_SPAWN_SECRET_INPUTS,
            ),
        ),
        state=HandleStateSpec(
            projection=HandleProjectionSpec(
                fields=(
                    HandleScalarProjection(
                        display_key="workdir",
                        source=HandleProjectionSource.DETAILS_ONLY,
                        clip=80,
                    ),
                )
            ),
        ),
    )

    # Mutable runtime state — not serialized.
    _call_times: collections.deque[float] = PrivateAttr(
        default_factory=collections.deque
    )
    _invocations: dict[str, ShellInvocationHandle] = PrivateAttr(default_factory=dict)

    # ── State introspection ───────────────────────────────────────────────────

    @property
    def alive(self) -> bool:
        """True if the session has not been explicitly closed."""
        return self.session is SessionState.OPEN

    @property
    def invocations(self) -> list[ShellInvocationHandle]:
        """All invocations spawned from this session (any status)."""
        return list(self._invocations.values())

    # ── HandleTool inner classes ──────────────────────────────────────────────

    class history(HandleTool):
        async def __call__(
            self, *, limit: int = _HISTORY_DEFAULT_LIMIT
        ) -> ToolCallOutcome[list[JsonObject]]:
            handle = self._handle
            if not isinstance(handle, ShellSessionHandle):
                raise TypeError(
                    "ShellSessionHandle.history called on wrong handle type"
                )
            if limit <= 0:
                raise ValueError(
                    "ShellSessionHandle.history: limit must be positive; "
                    f"limit={limit!r}"
                )
            result = await get_sandbox_ctx().sys_call(
                "shell.session_history",
                {
                    "session_id": handle.session_id,
                    "limit": limit,
                },
            )
            items, not_listed = _history_items(
                result, location="ShellSessionHandle.history"
            )
            summaries = [
                ShellSessionInvocationSummary.model_validate(item).model_dump(
                    mode="json"
                )
                for item in items
            ]
            return digest_outcome(
                summaries,
                lambda dumped: _invocation_history_digest(
                    dumped, records_not_listed=not_listed
                ),
            )

    class spawn(HandleTool):
        """Start a background command and return the asynchronous invocation Handle immediately."""

        async def __call__(
            self,
            command: list[str],
            timeout: int | None = DEFAULT_SHELL_TIMEOUT_SECONDS,
            env: dict[str, str | OpaqueSecretRef] | None = None,
            input: str | OpaqueSecretRef | None = None,
        ) -> ShellInvocationHandle:
            session = self._handle
            if not isinstance(session, ShellSessionHandle):
                raise TypeError("ShellSessionHandle.spawn called on wrong handle type")
            return await session._spawn(
                command,
                timeout,
                env,
                input=input,
            )

        @staticmethod
        def build_handle_method_data(
            handle: "ShellSessionHandle",
            parsed_args: JsonObject,
        ) -> JsonObject:
            return {
                "session_id": handle.session_id,
                "workdir": handle.workdir,
                "command": parsed_args.get("command") or [],
                "timeout": parsed_args.get("timeout"),
                "env": parsed_args.get("env"),
                "input": parsed_args.get("input"),
            }

        @staticmethod
        def finalize_handle_method_result(
            handle: "ShellSessionHandle",
            result: object,
        ) -> ShellInvocationHandle:
            result_data = _validated_json_object(
                result,
                op_name="ShellSessionHandle.spawn",
            )
            command_raw = result_data.get("command")
            if not isinstance(command_raw, list):
                raise RuntimeError("ShellSessionHandle.spawn: missing command list")
            invocation = ShellInvocationHandle(
                operation_id=OperationId(str(result_data.get("operation_id") or "")),
                invocation_id=str(result_data.get("invocation_id") or ""),
                command=tuple(str(part) for part in command_raw),
                session_id=handle.session_id,
            )
            handle._invocations[invocation.invocation_id] = invocation
            return invocation

    # ── Private implementation methods ────────────────────────────────────────

    async def _spawn(
        self,
        command: list[str],
        timeout: int | None = DEFAULT_SHELL_TIMEOUT_SECONDS,
        env: dict[str, str | OpaqueSecretRef] | None = None,
        *,
        input: str | OpaqueSecretRef | None = None,
    ) -> ShellInvocationHandle:
        """Start a background command and return the asynchronous invocation Handle immediately.

        ``env`` and ``input`` values each accept a plain string or an opaque
        secret reference. Perdura resolves references and injects the value
        into the subprocess environment / stdin below argv. A secret never
        appears on argv.
        """
        call = bind_shell_spawn(
            {"command": command, "timeout": timeout, "env": env, "input": input}
        )
        self._check_rate()
        ctx = get_sandbox_ctx()
        spawn_result = await ctx.sys_call(
            "shell.spawn",
            {
                "session_id": self.session_id,
                "workdir": self.workdir,
                "command": list(call.command),
                "timeout": call.timeout,
                "env": dict(call.env),
                "input": call.input,
            },
        )
        if not isinstance(spawn_result, dict):
            raise RuntimeError(
                "ShellSessionHandle.spawn: expected dict result from shell.spawn"
            )
        invocation_id = str(spawn_result.get("invocation_id") or "")
        operation_id = OperationId(str(spawn_result.get("operation_id") or ""))

        invocation = ShellInvocationHandle(
            operation_id=operation_id,
            invocation_id=invocation_id,
            command=call.command,
            session_id=self.session_id,
        )
        self._invocations[invocation_id] = invocation
        return invocation

    # ── Internal helpers ──────────────────────────────────────────────────────

    def _check_rate(self) -> None:
        """Enforce sliding-window rate limit."""
        if not self.rate:
            return
        now = time.monotonic()
        while self._call_times and now - self._call_times[0] > self.window:
            self._call_times.popleft()
        if len(self._call_times) >= self.rate:
            raise ShellRateLimitExceeded(rate=self.rate, window=self.window)
        self._call_times.append(now)


# ── Tool metadata descriptors ─────────────────────────────────────────────────


@builtin_tool(module="shell")
class ShellNewSessionTool(Tool):
    """Metadata descriptor for shell.new_session() — explicit session handle."""

    contract = tool_contract(
        name="new_session",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"shell.new_session"}),
        ),
        description=(
            "Open a persistent bash session so related commands can share cwd, "
            "environment, and installed packages; it is one persistent bash "
            "process, so spawn() calls inside it run one at a time in "
            "submission order -- open additional sessions to run commands "
            "concurrently.\n"
            "\n"
            "The agent controls how many sessions "
            "exist and when to close them. The returned session exposes spawn, "
            "history and close methods. Separate sessions stay isolated. The system "
            "terminal is not this session, and a nested ['bash', '-lc', ...] command "
            "does not persist its child shell's cd/export state. If the persistent "
            "bash process dies, the session is terminally failed; create a new "
            "session rather than assuming the old state was restored."
        ),
        signature="await shell.new_session() -> ShellSessionHandle",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.HANDLE,
        gist=ToolGist.VALUE,
        handle_type="ShellSessionHandle",
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(self) -> ShellSessionHandle:
        ctx = self._ctx
        session_id = uuid.uuid4().hex
        open_args: dict[str, str] = {
            "connect_id": session_id,
        }
        result = await ctx.sys_call("shell.new_session", open_args)
        if not isinstance(result, dict):
            raise RuntimeError(
                "shell.new_session: expected dict result from shell.new_session"
            )
        returned_session_id = str(result.get("session_id") or "")
        if returned_session_id != session_id:
            raise RuntimeError(
                "shell.new_session: returned session_id mismatch; "
                f"expected={session_id!r}, actual={returned_session_id!r}"
            )
        handle = ShellSessionHandle(
            session_id=session_id,
            workdir=ctx.workdir,
        )
        handle.mark_session_live()
        return handle


def _normalize_justification(value: object, *, operation: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{operation}: justification must be non-blank")
    return value.strip()


def _one_shot_handle(
    result: object,
    *,
    operation: str,
    execution_kind: ShellInvocationExecutionKind,
) -> ShellInvocationHandle:
    data = _validated_json_object(result, op_name=f"shell.{operation}")
    command = data.get("command")
    if not isinstance(command, list) or not command:
        raise RuntimeError(f"shell.{operation}: missing command list")
    return ShellInvocationHandle(
        operation_id=OperationId(str(data.get("operation_id") or "")),
        invocation_id=str(data.get("invocation_id") or ""),
        command=tuple(str(part) for part in command),
        session_id="",
        execution_kind=execution_kind.value,
        execution_boundary=(
            ShellInvocationExecutionBoundary.HOST.value
            if execution_kind is ShellInvocationExecutionKind.EXTERNAL
            else ShellInvocationExecutionBoundary.TASK_SANDBOX.value
        ),
    )


class _OneShotShellTool(Tool):
    execution_kind: ClassVar[ShellInvocationExecutionKind]
    operation: ClassVar[str]

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def _call(
        self,
        command: list[str],
        justification: str,
        timeout: int | None,
        cwd: str | None,
        env: dict[str, str | OpaqueSecretRef] | None,
        input: str | OpaqueSecretRef | None,
    ) -> ShellInvocationHandle:
        if (
            not isinstance(command, list)
            or not command
            or not all(isinstance(part, str) and part for part in command)
        ):
            raise TypeError(
                f"shell.{self.operation}: command must be a non-empty argv list"
            )
        reason = _normalize_justification(
            justification, operation=f"shell.{self.operation}"
        )
        timeout_value = _normalize_invocation_timeout(
            timeout,
            operation=f"shell.{self.operation}",
        )
        result = await self._ctx.sys_call(
            f"shell.{self.operation}",
            {
                "command": command,
                "justification": reason,
                "timeout": timeout_value,
                "cwd": cwd,
                "env": ShellDriver._coerce_env(env),
                "input": ShellDriver._coerce_secret_arg(input),
            },
        )
        return _one_shot_handle(
            result,
            operation=self.operation,
            execution_kind=self.execution_kind,
        )


@builtin_tool(module="shell")
class ShellSudoTool(_OneShotShellTool):
    """Run one approved command in the Task sandbox with elevated credentials."""

    operation = "sudo"
    execution_kind = ShellInvocationExecutionKind.SUDO
    contract = tool_contract(
        name="sudo",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"shell.sudo"}),
        ),
        description=(
            "Request ordinary Permission approval for one exact argv and run it "
            "once in the sandbox with elevated "
            "credentials; justification is required, the call is sessionless, "
            "and timeout=None runs it without a deadline, leaving the "
            "invocation durably pending until it completes, is cancelled, or "
            "its owner is cleaned up, since otherwise timeout expiry kills the "
            "process outright. A multi-line script is input='''...'''.\n"
            "\n"
            f"{SPAWN_TIMEOUT_GUIDANCE}"
            "Sessionless means it never changes a persistent "
            "Shell session. There is no interactive terminal. It returns a ShellInvocationHandle "
            "at once; the command's outcome arrives as that Handle's result in "
            "the Mailbox whether or not the Handle was kept."
        ),
        signature=(
            "await shell.sudo(command: list[str], justification: str, "
            f"timeout: int | None = {DEFAULT_SHELL_TIMEOUT_SECONDS}, "
            "cwd: str | None = None, "
            "env: dict[str, str | OpaqueSecretRef] | None = None, "
            "input: str | OpaqueSecretRef | None = None) -> ShellInvocationHandle"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="ShellInvocationHandle",
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
        secret_inputs=SHELL_SPAWN_SECRET_INPUTS,
    )

    async def __call__(
        self,
        command: list[str],
        justification: str,
        timeout: int | None = DEFAULT_SHELL_TIMEOUT_SECONDS,
        cwd: str | None = None,
        env: dict[str, str | OpaqueSecretRef] | None = None,
        input: str | OpaqueSecretRef | None = None,
    ) -> ShellInvocationHandle:
        return await self._call(
            command,
            justification,
            timeout,
            cwd,
            env,
            input,
        )


@builtin_tool(module="shell")
class ShellExternalTool(_OneShotShellTool):
    """Run one approved command directly through the Host process broker."""

    operation = "external"
    execution_kind = ShellInvocationExecutionKind.EXTERNAL
    contract = tool_contract(
        name="external",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"shell.external"}),
        ),
        description=(
            "Use this only when the command itself must run outside the "
            "Agent's sandbox -- a CLI that establishes its own nested "
            "sandbox or namespace and would conflict running inside the "
            "sandbox, or a system-level "
            "operation. Reading or searching an authorized file's content is "
            "not such a case; use shell.sudo, which stays inside the "
            "sandbox, or an ordinary file operation instead. "
            "Request ordinary Permission approval for one exact argv and run it "
            "once outside the "
            "bubblewrap boundary; justification is required, it is sessionless, "
            "and it runs as the Host's own account without elevating it. "
            "timeout=None "
            "runs it without a deadline, pending until it completes, is "
            "cancelled, since timeout expiry otherwise kills "
            "the process. A multi-line script is input='''...'''.\n"
            "\n"
            f"{SPAWN_TIMEOUT_GUIDANCE}"
            "There is no interactive terminal. It returns a ShellInvocationHandle "
            "at once; the command's outcome arrives as that Handle's result in "
            "the Mailbox whether or not the Handle was kept."
        ),
        signature=(
            "await shell.external(command: list[str], justification: str, "
            f"timeout: int | None = {DEFAULT_SHELL_TIMEOUT_SECONDS}, "
            "cwd: str | None = None, "
            "env: dict[str, str | OpaqueSecretRef] | None = None, "
            "input: str | OpaqueSecretRef | None = None) -> ShellInvocationHandle"
        ),
        tier=ToolTier.NAMED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="ShellInvocationHandle",
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
        secret_inputs=SHELL_SPAWN_SECRET_INPUTS,
    )

    async def __call__(
        self,
        command: list[str],
        justification: str,
        timeout: int | None = DEFAULT_SHELL_TIMEOUT_SECONDS,
        cwd: str | None = None,
        env: dict[str, str | OpaqueSecretRef] | None = None,
        input: str | OpaqueSecretRef | None = None,
    ) -> ShellInvocationHandle:
        return await self._call(
            command,
            justification,
            timeout,
            cwd,
            env,
            input,
        )


# ── ShellResource / ShellDriver — kernel-side VFS driver ─────────────────────


class ShellResource(FDResource):
    resource_type = "shell"

    def __init__(
        self,
        session_id: str = "",
        shared_resource_identity: str = "",
        close_session: Callable[[], Awaitable[None]] | None = None,
        release_shared: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.session_id = session_id
        self.shared_resource_identity = shared_resource_identity
        self._close_session = close_session
        self._release_shared = release_shared

    async def close(self) -> None:
        close_session = self._close_session
        if close_session is not None:
            await close_session()
            self._close_session = None

    async def release_shared(self, run_id: str) -> None:
        release_shared = self._release_shared
        if release_shared is not None:
            await release_shared(run_id)
            return
        raise RuntimeError(
            "ShellResource.release_shared: missing shared release hook; "
            f"session_id={self.session_id!r}, run_id={run_id!r}"
        )


def _protected_root_change_is_inert(
    started: SandboxProfile, current: SandboxProfile
) -> bool:
    """Whether only protected roots changed, and none this session could write.

    The Host protects every Context's own storage files, so opening another
    Context adds roots to every running Context's profile. A root that lies
    under scoped Host storage outside this session's grants was refused to it
    before and after, and the write decision for that root and each of its
    ancestors is unchanged; only such a change keeps the session.
    """

    if (
        started.model_copy(
            update={"file_protected_write_roots": current.file_protected_write_roots}
        )
        != current
    ):
        return False
    changed = set(started.file_protected_write_roots).symmetric_difference(
        current.file_protected_write_roots
    )
    writable = (
        *current.file_scoped_grants,
        *current.file_write_roots,
        *current.runtime_rw_paths,
        *(grant.path for grant in current.file_grants),
    )
    for root in changed:
        normalized = os.path.normpath(root)
        if any(
            os.path.normpath(path) == normalized
            or os.path.normpath(path).startswith(normalized + "/")
            for path in writable
        ):
            return False
        path = normalized
        while True:
            refused_before = sandbox_profile_excludes_path(
                started, path=path, op="write"
            ) or sandbox_profile_write_veto(started, path)
            refused_now = sandbox_profile_excludes_path(
                current, path=path, op="write"
            ) or sandbox_profile_write_veto(current, path)
            if refused_before != refused_now:
                return False
            parent = os.path.dirname(path)
            if parent == path:
                break
            path = parent
    return True


@dataclass
class _ShellSession:
    """Authoritative driver-side record for one live shell session.

    Single source of truth for the session's runtime state. The agent-side
    ShellSessionHandle stays an immutable identity-only value object; cwd and the
    sandbox boundary live here so there is no duplicated authority. ``workdir`` /
    ``shared_dir`` / ``process_boundary`` are retained so the session can be
    rebuilt only as a new immutable session identity when its profile changes.
    """

    session_id: str
    context_id: str
    workdir: Path
    shared_dir: Path | None
    process_boundary: ResolvedProcessBoundary
    sandbox_profile: SandboxProfile
    filesystem_plan: ExecutionFilesystemPlan
    shell: PersistentShellPort
    last_known_cwd: str
    release_driver_session: Callable[[], Awaitable[None]]
    context_owner: ContextShellLaunchOwner | None

    async def close(self) -> None:
        await self.release_driver_session()

    @property
    def writable_roots(self) -> tuple[str, ...]:
        """In-sandbox writable roots exactly as the effective profile states them.

        The profile already carries every logical destination the Task
        filesystem projection produced, so the agent-facing boundary is read
        from it rather than reconstructed from directory names here. The Host
        home is one of them when the profile presents it as a copy-on-write
        view: a write there succeeds and reaches only Task-private bytes, so an
        Agent told otherwise would be told something false.
        """
        process_home = self.sandbox_profile.process_home
        return tuple(
            sorted(
                {
                    os.path.realpath(str(self.workdir)),
                    *self.sandbox_profile.file_write_roots,
                    *(() if process_home is None else (process_home.host_home,)),
                }
            )
        )


def _withheld_roots(profile: SandboxProfile) -> tuple[str, ...]:
    """The roots this profile keeps unread or unwritten whatever is granted."""

    return tuple(sorted({*profile.file_excluded_roots, *profile.read_only_paths}))


def _profile_withheld_judgement(profile: SandboxProfile) -> Callable[[str], bool]:
    """Whether the profile keeps a path from every file operation.

    A hard exclusion or a scoped root outside its Host grants holds it, even
    when a writable root such as the Task's private temporary directory holds
    the same spelling.
    """

    def withheld(path: str) -> bool:
        return sandbox_profile_excludes_path(profile, path=path, op="read")

    return withheld


def _one_shot_runs_as() -> CommandRunsAs:
    """The identity a one-shot command actually runs as, for its card.

    One rule for both one-shot tools: root exactly when the Host identity is
    root. ``shell.external`` runs as the Host identity, and the elevated
    credential ``shell.sudo`` asks for exists only on a root Host; elsewhere
    its command runs with the person's own credential.
    """

    if os.name == "posix" and os.geteuid() == 0:
        return CommandRunsAs.ROOT
    return CommandRunsAs.PERSON


def _profile_system_path_judgement(profile: SandboxProfile) -> Callable[[str], bool]:
    """Whether the profile reaches a path only through the read-only Host root.

    Such a path is the Host's own system tree in this Task's view. Every other
    root the profile names -- the Task's own roots, granted directories, its
    private home, runtime paths, scoped and excluded storage -- is not, so a
    refusal there keeps its own explanation.
    """

    host_root = os.sep
    shows_host_root = host_root in profile.file_read_roots or any(
        grant.path == host_root for grant in profile.file_grants
    )
    other_roots = tuple(
        root
        for root in (
            *profile.file_read_roots,
            *profile.file_write_roots,
            *profile.file_protected_write_roots,
            *(grant.path for grant in profile.file_grants),
            *(refusal.path for refusal in profile.file_refusals),
            *profile.runtime_ro_paths,
            *profile.runtime_rw_paths,
            *profile.protected_directory_paths,
            *profile.file_excluded_roots,
            *profile.file_scoped_roots,
            *(
                ()
                if profile.process_home is None
                else (profile.process_home.host_home,)
            ),
        )
        if root != host_root
    )

    def system_path(path: str) -> bool:
        return shows_host_root and not any(
            path == root or path.startswith(root.rstrip(os.sep) + os.sep)
            for root in other_roots
        )

    return system_path


@runtime_checkable
class CancellableShellInvocation(Protocol):
    """An invocation that owns more than a future and must be told to stop.

    A one-shot invocation runs its own process, so cancelling its future
    alone would leave that process running. A session-spawned invocation
    does not satisfy this Protocol: the Agent's cancel ends it through its
    session, and a released Job's session is closed with the Job.
    """

    async def cancel(self) -> None: ...


@dataclass
class _OneShotInvocation:
    invocation_id: str
    future: asyncio.Future[ShellResult]
    process: OneShotShellProcessPort | None = None
    cancel_requested: bool = False

    @property
    def completion(self) -> asyncio.Future[ShellResult]:
        return self.future

    @property
    def running_as(self) -> ShellRunningAs | None:
        if self.future.done():
            return None
        if self.process is None:
            return ShellRunningAs.NOT_STARTED
        return ShellRunningAs.PROCESS_GROUP

    def output(self) -> ShellOutput:
        process = self.process
        if process is None:
            return ShellOutput(stdout="", stderr="")
        return process.output()

    async def cancel(self) -> None:
        self.cancel_requested = True
        process = self.process
        if process is not None:
            await process.cancel()
        if not self.future.done():
            self.future.cancel()


@dataclass(frozen=True)
class _LiveShellInvocation:
    context_id: ContextId
    invocation: ShellInvocationPort
    secrets: frozenset[str] = field(default_factory=frozenset, repr=False)


class PreparedShellOneShot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    command: tuple[str, ...] = Field(min_length=1)
    cwd: str
    timeout: int | None = None
    env: tuple[tuple[str, str | OpaqueSecretRef], ...] = ()
    input: str | OpaqueSecretRef | None = None
    justification: str = Field(min_length=1)
    invocation_id: str = Field(min_length=1)


class _OneShotInput(NamedTuple):
    """What a one-shot command reads or runs, for its leaving and its card."""

    digest: str | None
    script: CommandScript | None
    secret: SecretName | None


def _one_shot_input(request: PreparedShellOneShot) -> _OneShotInput:
    """The identity and shown text of a one-shot command's input.

    Text on standard input is part of the command a person approves, so its
    digest joins the leaving. A secret on standard input is named, never
    shown. An interpreter's inline program is already in the argv; the card
    shows it as the script when nothing is piped.
    """

    body = request.input
    if isinstance(body, OpaqueSecretRef):
        return _OneShotInput(
            digest=secret_stdin_digest(body.name),
            script=None,
            secret=SecretName(body.name),
        )
    if body:
        return _OneShotInput(
            digest=stdin_digest(body),
            script=CommandScript.of(CommandScriptSource.STDIN, body),
            secret=None,
        )
    inline = inline_program(request.command)
    return _OneShotInput(
        digest=None,
        script=None
        if not inline
        else CommandScript.of(CommandScriptSource.ARGUMENT, inline),
        secret=None,
    )


@dataclass
class _ShellLaunchLease:
    target: FilesystemTargetPort
    directory: FilesystemDirectoryPort
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases
    recheck: Callable[[StepKernelCtx], None]
    task_environment: PreparedTaskEnvironmentPort | None
    transferred: bool = False
    released: bool = False

    def close(self) -> None:
        if not self.transferred:
            self.release()

    def release(self) -> None:
        if not self.released:
            self.released = True
            if self.task_environment is not None:
                self.task_environment.close()
            self.directory.close()
            self.target.close()


class PreparedShellSpawn(ShellSpawnArguments):
    session_id: str = Field(min_length=1)
    workdir: str = ""
    invocation_id: str = Field(min_length=1)


class PreparedShellSession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=1)
    workdir: str | None = None


@dataclass(frozen=True)
class PreparedPersistentShellSession:
    launch: Callable[[ShellLaunchContext], Awaitable[None]]
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases
    close: Callable[[], None]


def _session_write_requirement(
    ctx: ShellLaunchContext, session_id: str
) -> PermissionRequirement:
    return PermissionRequirement(
        object=RuntimeResourcePermissionObject(
            instance_id=ctx.instance_id,
            context_id=ctx.context_id,
            resource_kind="shell_session",
            resource_identity=session_id,
        ),
        level=PermissionLevel.READ_WRITE,
    )


class PreparedShellResource(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = ""
    invocation_id: str = ""
    operation_id: str = ""
    limit: int = Field(default=50, gt=0)


class ShellInvocationCallWire(BaseModel):
    """Invocation-method wire, including handle execution identity.

    ``cancel`` sends ``ShellInvocationHandle`` identity. Kind and boundary are
    checked against the canonical operation record and are not retained on the
    prepared resource. Omitting both states no execution claim and does not
    select a boundary; stating one without the other is refused.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = ""
    invocation_id: str = ""
    operation_id: str = ""
    limit: int = Field(default=50, gt=0)
    execution_kind: ShellInvocationExecutionKind | None = None
    execution_boundary: ShellInvocationExecutionBoundary | None = None


def _prepared_invocation_call(
    arguments: JsonObject,
) -> tuple[
    PreparedShellResource,
    tuple[ShellInvocationExecutionKind, ShellInvocationExecutionBoundary] | None,
]:
    """Validate an invocation wire, then keep the prepared resource locator."""

    wire = ShellInvocationCallWire.model_validate(arguments)
    prepared = PreparedShellResource(
        session_id=wire.session_id,
        invocation_id=wire.invocation_id,
        operation_id=wire.operation_id,
        limit=wire.limit,
    )
    kind = wire.execution_kind
    boundary = wire.execution_boundary
    if kind is None and boundary is None:
        return prepared, None
    if kind is None or boundary is None:
        raise ValueError(
            "shell invocation identity requires execution_kind and "
            "execution_boundary together"
        )
    return prepared, (kind, boundary)


class ShellDriver(ResourceDriver):
    resource_type = "shell"

    def __init__(
        self,
        blocklist: list[str],
        *,
        process_registry: object | None = None,
        open_shell_session: OpenPersistentShellSessionPort,
        execution_environment: ShellExecutionEnvironmentPort,
        boundary_violation_detector: ShellBoundaryViolationDetector,
        open_task_shell_process: OpenOneShotShellProcessPort | None = None,
        open_external_shell_process: OpenOneShotShellProcessPort | None = None,
    ) -> None:
        self._blocklist = [p.lower() for p in blocklist]
        self._process_registry = process_registry
        self._open_shell_session_port = open_shell_session
        self._execution_environment = execution_environment
        self._detect_boundary_violation = boundary_violation_detector
        self._open_task_shell_process_port = open_task_shell_process
        self._open_external_shell_process_port = open_external_shell_process
        # Host-side shell session pool: session_id → authoritative session record.
        self._sessions: dict[str, _ShellSession] = {}
        # Session identities this driver stopped. A stopped identity is never
        # rebuilt: the external bash process, its cwd and its exported
        # environment are gone, so silently starting a fresh process under the
        # old name would hand the Agent a different resource wearing the same
        # identity. Scoped to this driver instance, exactly like _sessions, so a
        # host restart still admits the reconnect path.
        self._released_sessions: dict[str, str] = {}
        self._invocations: dict[str, _LiveShellInvocation] = {}
        self._completions = HandleCompletionTasks()
        self._sessions_lock = asyncio.Lock()

    def _shell(self, session_id: str) -> PersistentShellPort | None:
        session = self._sessions.get(session_id)
        return session.shell if session is not None else None

    def _require_not_closed(self, session_id: str, ctx: ShellLaunchContext) -> None:
        """Refuse a session this Context held and has since closed, as closed."""
        live = self._sessions.get(session_id)
        granted = grant_held_resource(
            str(ctx.context_id),
            HeldObservation(
                owner_context_id=live.context_id
                if live is not None
                else self._released_sessions.get(session_id),
                resource=live,
            ),
        )
        if isinstance(granted, Failure) and (
            granted.failure().kind is RefusalKind.RESOURCE_CLOSED
        ):
            raise ResourceClosed(
                resource="shell_session", identity={"session_id": session_id}
            )

    def _require_held_session(
        self, session_id: str, ctx: StepKernelCtx
    ) -> _ShellSession:
        """The one holder and liveness check of a live shell session call."""
        self._require_not_closed(session_id, ctx)
        live = self._sessions.get(session_id)
        granted = grant_held_resource(
            str(ctx.context_id),
            HeldObservation(
                owner_context_id=(
                    None
                    if live is None or live.context_owner is not None
                    else live.context_id
                ),
                resource=live,
            ),
        )
        if isinstance(granted, Failure):
            raise RuntimeError(
                f"[ShellDriver] session access denied: session_id={session_id!r}"
            )
        held = granted.unwrap().resource
        if not isinstance(held, _ShellSession):
            raise TypeError("A held shell session is a _ShellSession")
        return held

    def _grant_session_holder(
        self, session_id: str, ctx: ShellLaunchContext
    ) -> _ShellSession | None:
        """The one holder check of a shell session; an absent session is reconnected."""
        live = self._sessions.get(session_id)
        if live is None:
            return None
        if live.context_owner is not None:
            raise PermissionError("Shell receiver belongs to a subscription firing")
        granted = grant_held_resource(
            str(ctx.context_id),
            HeldObservation(owner_context_id=live.context_id, resource=live),
        )
        if isinstance(granted, Failure):
            raise PermissionError("Shell session belongs to another owner")
        return live

    def shell_session_is_owned(
        self,
        *,
        context_id: str,
        session_id: str,
        run_id: str,
    ) -> bool:
        session = self._sessions.get(session_id)
        return (
            session is not None
            and session.context_owner is None
            and session.context_id == context_id
            and bool(run_id)
        )

    held_handle_types: ClassVar[frozenset[str]] = frozenset(
        {ShellSessionHandle.contract.handle_type}
    )

    def holds(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> bool:
        """Whether this driver's table holds the shell session for *context_id*.

        A session leaves the table when it is closed or its filesystem profile
        is revoked. A bash process that died without a call noticing is still
        in the table and is found by the next call.
        """
        session = self._sessions.get(str(identity.get("session_id") or ""))
        return (
            session is not None
            and session.context_owner is None
            and session.context_id == str(context_id)
        )

    def recorded_end(
        self,
        identity: Mapping[str, JsonValue],
        *,
        context_id: ContextId,
    ) -> SessionState | None:
        released_by = self._released_sessions.get(str(identity.get("session_id") or ""))
        return SessionState.CLOSED if released_by == str(context_id) else None

    def held_by(
        self, *, context_id: ContextId, run_id: RunId
    ) -> tuple[HeldResource, ...]:
        """Every shell session this driver holds for the Context."""

        return tuple(
            HeldResource(
                handle_type=ShellSessionHandle.contract.handle_type,
                identity=(("session_id", session_id),),
            )
            for session_id, session in sorted(self._sessions.items())
            if session.context_id == str(context_id) and session.context_owner is None
        )

    async def release_held(
        self, resource: HeldResource, *, context_id: ContextId, run_id: RunId
    ) -> None:
        """Close one shell session `held_by` returned for the same Task."""

        session_id = str(dict(resource.identity)["session_id"])
        if not self.shell_session_is_owned(
            context_id=str(context_id), session_id=session_id, run_id=str(run_id)
        ):
            return
        await self._close_shell_session(session_id)

    def _private_home_shell_judgement(
        self, profile: SandboxProfile
    ) -> tuple[Callable[[str], bool], Callable[[str], bool]]:
        """The profile's read judgement and its uncovered private-home miss.

        ``readable_roots`` stays empty beside these: a filesystem-root read
        root must not count as admitting the private home, and the upper layer
        is what says whether a miss is the Task's own file.
        """

        def read_allowed(path: str) -> bool:
            return sandbox_profile_allows(
                profile,
                scope=AccessScope.FILE,
                op="read",
                selectors={"path": path},
            )

        def home_miss(path: str) -> bool:
            return private_home_read_crosses(
                profile,
                path,
                exists=lambda candidate: (
                    None
                    if profile.process_home is None
                    else task_upper_entry(profile.process_home, candidate)
                ),
            )

        return read_allowed, home_miss

    def _augment_with_boundary(
        self,
        data: dict[str, object],
        session_id: str,
        *,
        operation_id: str,
        network: tuple[PermissionRefusal, ...] | None = None,
        process_boundary: ResolvedProcessBoundary | None = None,
        writable_roots: tuple[str, ...] = (),
        sandbox_profile: SandboxProfile | None = None,
        cwd: str = "",
        askable: bool = True,
    ) -> dict[str, object]:
        """Attach this invocation's exact authority refusals and File evidence.

        Read-only: the kernel and the Host egress authority already enforced
        their boundaries; this surfaces what they refused so the agent learns
        the writable roots, the denied path when recoverable, and the exact
        Network endpoints no permission reached. A transport observation — a
        reset connection, a TLS end-of-file, a proxy's 403 — is never read here:
        the refusal itself is the authority, and it arrives structured.
        """
        session = self._sessions.get(session_id)
        if session is None and process_boundary is None:
            return _merge_network_refusals(data, network or ())
        if network is not None:
            resolved_network = network
        elif session is not None:
            resolved_network = session.shell.close_network_invocation(operation_id)
        else:
            resolved_network = ()
        exit_code = data.get("exit_code")
        stderr = data.get("stderr")
        if not isinstance(stderr, str):
            return _merge_network_refusals(data, resolved_network)
        exit_code_value = exit_code if isinstance(exit_code, int) else None
        if session is not None:
            resolved_boundary = session.process_boundary
            resolved_roots = session.writable_roots
            resolved_profile: SandboxProfile | None = session.sandbox_profile
            resolved_cwd = os.path.realpath(session.shell.get_cwd())
        else:
            resolved_boundary = process_boundary
            resolved_roots = writable_roots
            resolved_profile = sandbox_profile
            resolved_cwd = os.path.realpath(cwd or ".")
        if resolved_boundary is None:
            return _merge_network_refusals(data, resolved_network)
        read_allowed = None
        home_miss = None
        withheld = None
        system_path = None
        if resolved_profile is not None:
            read_allowed, home_miss = self._private_home_shell_judgement(
                resolved_profile
            )
            withheld = _profile_withheld_judgement(resolved_profile)
            system_path = _profile_system_path_judgement(resolved_profile)
        fields = self._detect_boundary_violation(
            exit_code=exit_code_value,
            stderr=stderr,
            writable_roots=resolved_roots,
            cwd=resolved_cwd,
            process_boundary=resolved_boundary,
            readable_roots=(),
            withheld_roots=(
                () if resolved_profile is None else _withheld_roots(resolved_profile)
            ),
            home_miss=home_miss,
            read_allowed=read_allowed,
            withheld=withheld,
            system_path=system_path,
        )
        if fields is None:
            return _merge_network_refusals(data, resolved_network)
        return _merge_network_refusals({**data, **fields}, resolved_network)

    @classmethod
    def operation_declarations(
        cls,
    ) -> tuple[KernelOperationRegistration, ...]:
        providers = (
            ("shell.new_session", cls.shell_new_session),
            ("shell.spawn", cls.shell_spawn),
            ("shell.sudo", cls.shell_sudo),
            ("shell.external", cls.shell_external),
            ("shell.invocation_cancel", cls.shell_invocation_cancel),
            ("shell.invocation_history", cls.shell_invocation_history),
            ("shell.invocation_observe", cls.shell_invocation_observe),
            ("shell.session_history", cls.shell_session_history),
            ("shell.close", cls.shell_close),
        )
        return tuple(
            # Runtime-owned shells and processes: a spawn returns, and a close
            # or cancel stops a local process.
            kernel_op(
                name,
                provider,
                ceiling=SyscallCeiling.LOCAL,
                prepare={
                    "shell.sudo": KernelPreparationBinding(
                        cls.prepare_sudo, owner_type=cls
                    ),
                    "shell.external": KernelPreparationBinding(
                        cls.prepare_external, owner_type=cls
                    ),
                    "shell.spawn": KernelPreparationBinding(
                        cls.prepare_spawn, owner_type=cls
                    ),
                    "shell.new_session": KernelPreparationBinding(
                        cls.prepare_new_session, owner_type=cls
                    ),
                    "shell.invocation_cancel": KernelPreparationBinding(
                        cls.prepare_invocation_cancel, owner_type=cls
                    ),
                    "shell.invocation_history": KernelPreparationBinding(
                        cls.prepare_invocation_history, owner_type=cls
                    ),
                    "shell.invocation_observe": KernelPreparationBinding(
                        cls.prepare_invocation_observe, owner_type=cls
                    ),
                    "shell.session_history": KernelPreparationBinding(
                        cls.prepare_session_history, owner_type=cls
                    ),
                    "shell.close": KernelPreparationBinding(
                        cls.prepare_close, owner_type=cls
                    ),
                }.get(name),
            )
            for name, provider in providers
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    async def prepare_sudo(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_one_shot(
            arguments, ctx, kind=ShellInvocationExecutionKind.SUDO
        )

    async def prepare_external(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_one_shot(
            arguments, ctx, kind=ShellInvocationExecutionKind.EXTERNAL
        )

    async def _prepare_one_shot(
        self,
        arguments: JsonObject,
        ctx: StepKernelCtx,
        *,
        kind: ShellInvocationExecutionKind,
    ) -> PreparedEffectPort:
        raw = dict(arguments)
        values = self._coerce_env(raw.get("env"))
        raw["env"] = tuple(
            (
                name,
                value
                if isinstance(value, str | OpaqueSecretRef)
                else OpaqueSecretRef.model_validate(value),
            )
            for name, value in values.items()
        )
        body = self._agent_input_body(raw)
        raw["input"] = (
            OpaqueSecretRef.model_validate(body) if isinstance(body, dict) else body
        )
        raw["cwd"] = str(raw.get("cwd") or ctx.workdir or ".")
        raw["invocation_id"] = str(raw.get("invocation_id") or uuid.uuid4().hex)
        request = PreparedShellOneShot.model_validate(raw)
        if not Path(request.cwd).is_absolute():
            raise ValueError("Shell cwd must be absolute")
        _normalize_invocation_timeout(request.timeout, operation=f"shell.{kind.value}")
        _normalize_justification(request.justification, operation=f"shell.{kind.value}")
        reject_secret_placeholders(request.command, sink="shell.command")
        blocked = _matched_blocklist_rule(request.command, self._blocklist)
        if blocked is not None:
            raise ShellCommandBlocked(rule=blocked)
        target = await ctx.prepare_file_service_target(
            request.cwd, required_access=FileAccess.READ_ONLY
        )
        try:
            admission = await ctx.admit_filesystem(
                target, required_access=FileAccess.READ_ONLY
            )
            directory = target.retain_directory(admission.observation)
            try:
                cwd_requirement = admission.requirement
                principal = self._execution_environment(kind, ctx)
                command_input = _one_shot_input(request)
                # The leaving names this exact command and its standard input
                # in this directory, so a grant of it is not a grant of every
                # command or script run there.
                environment_requirement = PermissionRequirement(
                    object=principal.model_copy(
                        update={
                            "argv": tuple(request.command),
                            "cwd": target.canonical_path,
                            "input_digest": command_input.digest,
                        }
                    ),
                    level=PermissionLevel.READ_WRITE,
                )
                action = CommandAction(
                    operation=CommandOperation.SUDO
                    if kind is ShellInvocationExecutionKind.SUDO
                    else CommandOperation.EXTERNAL,
                    argv=tuple(request.command),
                    cwd=target.canonical_path,
                    runs_as=_one_shot_runs_as(),
                    justification=request.justification.strip(),
                    runs_any_code=command_runs_any_code(tuple(request.command)),
                    script=command_input.script,
                    stdin_secret=command_input.secret,
                )
                task_environment = (
                    await ctx.prepare_task_environment(
                        workdir=Path(target.canonical_path), shared_dir=ctx.shared_dir
                    )
                    if kind is ShellInvocationExecutionKind.SUDO
                    else None
                )
                requirements = (
                    environment_requirement,
                    cwd_requirement,
                    *(
                        task_environment.requirements
                        if task_environment is not None
                        else ()
                    ),
                )
                ownership = ctx.filesystem_ownership
                aliases = tuple(
                    dict.fromkeys(
                        (
                            (cwd_requirement, admission.refusal_aliases),
                            *(
                                task_environment.refusal_aliases
                                if task_environment is not None
                                else ()
                            ),
                        )
                    )
                )
                request = request.model_copy(update={"cwd": target.canonical_path})
            except BaseException:
                directory.close()
                raise
        except BaseException:
            target.close()
            raise

        def recheck(current: StepKernelCtx) -> None:
            if (current.instance_id, current.context_id, current.run_id) != (
                ctx.instance_id,
                ctx.context_id,
                ctx.run_id,
            ):
                raise PermissionError("Prepared Shell command belongs to another Run")

            directory.require_current()
            if task_environment is not None:
                task_environment.require_current()
            if self._execution_environment(kind, current) != principal:
                raise PermissionError("Prepared Shell principal has changed")

        lease = _ShellLaunchLease(
            target,
            directory,
            requirements,
            ownership,
            aliases,
            recheck,
            task_environment,
        )

        async def execute(
            frozen: PreparedShellOneShot, current: StepKernelCtx
        ) -> JsonValue:
            async with current.authorized_execution(
                requirements,
                ownership=ownership,
                refusal_aliases=aliases,
                verify=(target,),
            ):
                lease.recheck(current)
                payload = frozen.model_dump(mode="python")
                payload["command"] = list(frozen.command)
                payload["env"] = dict(frozen.env)
                result = await self._submit_one_shot_shell_operation(
                    payload, current, execution_kind=kind, launch_intent=lease
                )
                return _JSON_OBJECT_ADAPTER.validate_python(result)

        return PreparedEffect(
            provider_input=request,
            _execute=execute,
            requirements=requirements,
            ownership=ownership,
            refusal_aliases=aliases,
            _close=lease.close,
            display=action,
        )

    async def prepare_spawn(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        call = bind_shell_spawn(arguments)
        request = validate_tool_arguments(
            PreparedShellSpawn,
            {
                **arguments,
                "command": call.command,
                "timeout": call.timeout,
                "env": call.env,
                "input": call.input,
                "invocation_id": str(
                    arguments.get("invocation_id") or uuid.uuid4().hex
                ),
            },
            hints={"command": SHELL_SPAWN_COMMAND_HINT},
        )
        reject_secret_placeholders(request.command, sink="shell.command")
        blocked = _matched_blocklist_rule(request.command, self._blocklist)
        if blocked is not None:
            raise ShellCommandBlocked(rule=blocked)
        session = self._grant_session_holder(request.session_id, ctx)
        principal = self._execution_environment(
            ShellInvocationExecutionKind.PERSISTENT_SESSION, ctx
        )
        environment_requirement = PermissionRequirement(
            object=principal, level=PermissionLevel.READ_WRITE
        )
        session_requirement = _session_write_requirement(ctx, request.session_id)
        session_preparation = await self.prepare_new_session(
            {"connect_id": request.session_id, "workdir": request.workdir or None}, ctx
        )
        requirements = (
            *session_preparation.requirements,
            environment_requirement,
            session_requirement,
        )
        ownership = (
            *session_preparation.ownership,
            environment_requirement,
            session_requirement,
        )
        aliases = session_preparation.refusal_aliases

        async def execute(
            frozen: PreparedShellSpawn, current: StepKernelCtx
        ) -> JsonValue:
            if (current.instance_id, current.context_id, current.run_id) != (
                ctx.instance_id,
                ctx.context_id,
                ctx.run_id,
            ):
                raise PermissionError("Prepared Shell command belongs to another Run")
            await session_preparation.invoke(current)
            active_session = self._sessions.get(frozen.session_id)
            if active_session is None or (
                session is not None and active_session is not session
            ):
                raise PermissionError("Prepared Shell session has been replaced")
            if (
                self._execution_environment(
                    ShellInvocationExecutionKind.PERSISTENT_SESSION, current
                )
                != principal
            ):
                raise PermissionError("Prepared Shell principal has changed")
            async with current.authorized_execution(
                requirements, ownership=ownership, refusal_aliases=aliases
            ) as plan:
                async with self._sessions_lock:
                    await self._reject_revoked_profile(
                        frozen.session_id, filesystem_plan=plan
                    )
                resource = self._new_shell_resource(
                    frozen.session_id, context_id=current.context_id
                )
                result = await self.write(
                    resource,
                    {
                        "mode": "spawn",
                        "command": list(frozen.command),
                        "timeout": frozen.timeout,
                        "env": dict(frozen.env),
                        "input": frozen.input,
                        "invocation_id": frozen.invocation_id,
                    },
                    current,
                    expected_session=active_session,
                )
                return {
                    **_JSON_OBJECT_ADAPTER.validate_python(result),
                    "command": list(frozen.command),
                }

        return PreparedEffect(
            provider_input=request,
            _execute=execute,
            requirements=requirements,
            ownership=ownership,
            refusal_aliases=aliases,
            _close=session_preparation.close,
        )

    async def prepare_new_session(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = PreparedShellSession.model_validate(arguments)
        if request.connect_id.startswith("event-"):
            raise PermissionError("A subscription receiver belongs to its firing")
        owner = StepShellLaunchOwner(ctx.run_id)
        prepared = await self.prepare_persistent_session(request, ctx, owner)

        async def execute(
            frozen: PreparedShellSession, current: StepKernelCtx
        ) -> JsonValue:
            if current.run_id != owner.run_id:
                raise PermissionError("Prepared Shell session belongs to another Run")
            await prepared.launch(current)
            return {"session_id": frozen.connect_id}

        return PreparedEffect(
            provider_input=request,
            _execute=execute,
            requirements=prepared.requirements,
            ownership=prepared.ownership,
            refusal_aliases=prepared.refusal_aliases,
            _close=prepared.close,
        )

    async def prepare_persistent_session(
        self,
        request: PreparedShellSession,
        ctx: ShellLaunchContext,
        owner: ShellLaunchOwner,
        *,
        before_open: ShellReleaseFence | None = None,
        initial_operation_id: OperationId | None = None,
        invocation_requirements: tuple[PermissionRequirement, ...] = (),
    ) -> PreparedPersistentShellSession:
        self._reject_released_session(request.connect_id, ctx)
        session = self._grant_session_holder(request.connect_id, ctx)
        if not isinstance(owner, StepShellLaunchOwner) and session is not None:
            raise PermissionError("A Context invocation requires a fresh Shell session")
        workdir = (
            session.workdir
            if session is not None
            else Path(request.workdir or ctx.workdir or ".")
        )
        if not workdir.is_absolute():
            raise ValueError("Shell session workdir must be absolute")
        target = await ctx.prepare_file_service_target(
            str(workdir), required_access=FileAccess.READ_ONLY
        )
        try:
            admission = await ctx.admit_filesystem(
                target, required_access=FileAccess.READ_ONLY
            )
            directory = target.retain_directory(admission.observation)
            try:
                cwd_requirement = admission.requirement
                environment = self._execution_environment(
                    ShellInvocationExecutionKind.PERSISTENT_SESSION, ctx
                )
                environment_requirement = PermissionRequirement(
                    object=environment, level=PermissionLevel.READ_WRITE
                )
                task_environment = (
                    await ctx.prepare_task_environment(
                        workdir=Path(target.canonical_path), shared_dir=ctx.shared_dir
                    )
                    if session is None
                    else None
                )
                requirements = (
                    environment_requirement,
                    cwd_requirement,
                    *invocation_requirements,
                    *(
                        task_environment.requirements
                        if task_environment is not None
                        else ()
                    ),
                )
                ownership = (
                    *ctx.filesystem_ownership,
                    environment_requirement,
                    *invocation_requirements,
                )
                aliases = tuple(
                    dict.fromkeys(
                        (
                            (cwd_requirement, admission.refusal_aliases),
                            *(
                                task_environment.refusal_aliases
                                if task_environment is not None
                                else ()
                            ),
                        )
                    )
                )
            except BaseException:
                directory.close()
                raise
        except BaseException:
            target.close()
            raise

        async def launch(current: ShellLaunchContext) -> None:
            if not isinstance(owner, StepShellLaunchOwner) and current is not ctx:
                raise PermissionError(
                    "Prepared Shell session belongs to another invocation"
                )
            if (current.instance_id, current.context_id) != (
                ctx.instance_id,
                ctx.context_id,
            ):
                raise PermissionError(
                    "Prepared Shell session belongs to another Context"
                )
            if (
                self._execution_environment(
                    ShellInvocationExecutionKind.PERSISTENT_SESSION, current
                )
                != environment
            ):
                raise PermissionError("Prepared Shell principal has changed")
            task_dotenv = (
                await task_environment.capture(
                    current,
                    requirements=requirements,
                    ownership=ownership,
                    refusal_aliases=aliases,
                )
                if task_environment is not None
                else CapturedTaskDotenv(job_text=None, task_text=None)
            )
            async with current.authorized_execution(
                requirements,
                ownership=ownership,
                refusal_aliases=aliases,
                verify=(target,),
            ) as plan:
                directory.require_current()
                if task_environment is not None:
                    task_environment.require_current()
                async with self._sessions_lock:
                    if self._sessions.get(request.connect_id) is not session:
                        raise PermissionError(
                            "Prepared Shell session has been replaced"
                        )
                    self._reject_released_session(request.connect_id, current)
                    if session is not None:
                        await self._reject_revoked_profile(
                            request.connect_id, filesystem_plan=plan
                        )
                    else:
                        if before_open is not None:
                            await before_open()
                        await self._open_shell_session(
                            request.connect_id,
                            str(current.context_id),
                            Path(target.canonical_path),
                            current.shared_dir,
                            owner,
                            current.process_boundary,
                            plan.profile,
                            current.network_egress,
                            current.task_session_controlled_routes,
                            filesystem_plan=plan,
                            launch_directory=directory,
                            task_dotenv=task_dotenv,
                            initial_operation_id=initial_operation_id,
                        )

        def close() -> None:
            if task_environment is not None:
                task_environment.close()
            directory.close()
            target.close()

        return PreparedPersistentShellSession(
            launch=launch,
            requirements=requirements,
            ownership=ownership,
            refusal_aliases=aliases,
            close=close,
        )

    async def run_subscription_spawn(
        self,
        *,
        ctx: ShellLaunchContext,
        owner: ContextShellLaunchOwner,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        call: ShellSpawnArguments,
        authorize_open: Callable[[], Awaitable[ResolvedSecretArguments | None]],
        stdout_limit: int | None = None,
    ) -> SubscriptionShellOutcome:
        self._validate_session_command(call.command)
        if identity.command != call.command:
            raise PermissionError("Spawn arguments differ from the recorded invocation")
        env = self._coerce_env(dict(call.env))
        require_caller_environment_names(
            dict.fromkeys(env, ""), source="shell invocation environment"
        )
        resolved: ResolvedSecretArguments | None = None

        async def before_open() -> None:
            nonlocal resolved
            resolved = await authorize_open()

        prepared = await self.prepare_persistent_session(
            PreparedShellSession(connect_id=identity.session_id),
            ctx,
            owner,
            before_open=before_open,
            initial_operation_id=operation_id,
            invocation_requirements=(
                _session_write_requirement(ctx, identity.session_id),
            ),
        )
        session = None
        completion: HandleCompletion | None = None

        async def capture(outcome: HandleCompletion) -> None:
            nonlocal completion
            completion = outcome

        try:
            await prepared.launch(ctx)
            session = self._sessions[identity.session_id]
            if session.context_owner != owner:
                raise PermissionError(
                    "Prepared Shell receiver belongs to another invocation"
                )
            if stdout_limit is not None:
                if not isinstance(session.shell, BoundedShellCapture):
                    raise OperationRefused(
                        "This shell cannot bound App command output."
                    )
                session.shell.bound_output(stdout_limit)
            with bound_secret_arguments(resolved):
                invocation, secrets = await self._launch_persistent_invocation(
                    session.shell,
                    identity=identity,
                    operation_id=operation_id,
                    timeout=call.timeout,
                    env=env,
                    stdin=call.input,
                    network_egress=ctx.network_egress,
                    before_release=None,
                )
            self._invocations[identity.invocation_id] = _LiveShellInvocation(
                ctx.context_id, invocation, secrets
            )
            await self._record_shell_outcome(
                invocation.completion,
                complete=capture,
                operation_id=operation_id,
                identity=identity,
                injected_secrets=secrets,
                askable=False,
                timeout_seconds=None if call.timeout is None else float(call.timeout),
            )
        finally:
            self._invocations.pop(identity.invocation_id, None)
            try:
                try:
                    prepared.close()
                finally:
                    if session is not None:
                        with CancelScope(shield=True):
                            await session.close()
            except Exception as error:
                if completion is None:
                    raise ShellReceiverReleaseUncertain(
                        "The Shell receiver did not confirm exit"
                    ) from error
                logger.opt(exception=error).warning(
                    "Shell receiver release failed after completion; operation_id={}",
                    operation_id,
                )
        if completion is None:
            raise RuntimeError("The Context's Shell invocation has no outcome")
        return SubscriptionShellOutcome(
            completion=completion,
            execution=invocation.execution_interval()
            if isinstance(invocation, ObservedShellInvocation)
            else None,
        )

    async def _prepare_resource(
        self, arguments: JsonObject, ctx: StepKernelCtx, *, operation: str
    ) -> PreparedEffectPort:
        invocation_call = operation in {
            "invocation_cancel",
            "invocation_history",
            "invocation_observe",
        }
        execution_claim: (
            tuple[ShellInvocationExecutionKind, ShellInvocationExecutionBoundary] | None
        ) = None
        if invocation_call:
            request, execution_claim = _prepared_invocation_call(arguments)
        else:
            request = PreparedShellResource.model_validate(arguments)
        session = self._sessions.get(request.session_id)
        record_identity = None
        invocation_origin = None
        history_proof = None
        if invocation_call:
            operations = require_run_owned_operations(ctx)
            record = operations.handle_operation_record(
                OperationId(request.operation_id)
            )
            if record is None or record.context_id != ctx.context_id:
                raise PermissionError("Shell invocation belongs to another Context")
            if not isinstance(record.request.arguments, dict):
                raise PermissionError("Shell invocation has no canonical identity")
            if isinstance(record.origin, EventOperationOrigin):
                await operations.require_subscription_spawn(record.operation_id)
                invocation_origin = record.origin
            record_identity = ShellInvocationIdentity.model_validate(
                record.request.arguments.get("identity")
            )
            claimed_kind = record_identity.execution_kind
            claimed_boundary = record_identity.execution_boundary
            if execution_claim is not None:
                claimed_kind, claimed_boundary = execution_claim
            if (
                record_identity.invocation_id,
                record_identity.session_id,
                record_identity.execution_kind,
                record_identity.execution_boundary,
            ) != (
                request.invocation_id,
                request.session_id,
                claimed_kind,
                claimed_boundary,
            ):
                raise PermissionError("Shell invocation identity does not match")
            resource_kind = "shell_invocation"
            resource_identity = request.operation_id
        else:
            if request.session_id.startswith("event-"):
                raise PermissionError("A subscription receiver belongs to its firing")
            self._require_not_closed(request.session_id, ctx)
            if operation == "session_history" and session is None:
                for candidate in require_run_owned_operations(
                    ctx
                ).handle_operation_records():
                    if candidate.context_id != ctx.context_id or not isinstance(
                        candidate.request.arguments, dict
                    ):
                        continue
                    identity = candidate.request.arguments.get("identity")
                    if (
                        isinstance(identity, dict)
                        and identity.get("kind") == "shell_invocation"
                        and identity.get("session_id") == request.session_id
                    ):
                        history_proof = (
                            candidate.operation_id,
                            ShellInvocationIdentity.model_validate(identity),
                        )
                        break
            if not request.session_id or (
                history_proof is None
                and (
                    session is None
                    or not self.shell_session_is_owned(
                        context_id=ctx.context_id,
                        session_id=request.session_id,
                        run_id=str(ctx.run_id),
                    )
                )
            ):
                raise PermissionError(
                    "Shell session has no owning live or canonical record"
                )
            resource_kind = "shell_session"
            resource_identity = request.session_id
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind=resource_kind,
                resource_identity=resource_identity,
            ),
            level=PermissionLevel.READ_WRITE
            if operation in {"invocation_cancel", "close"}
            else PermissionLevel.READ,
        )

        # The existing canonical operation/session records establish ownership;
        # explicit NONE is still evaluated by the sole current resolver.
        async def execute(
            frozen: PreparedShellResource, current: StepKernelCtx
        ) -> JsonValue:
            if (current.instance_id, current.context_id, current.run_id) != (
                ctx.instance_id,
                ctx.context_id,
                ctx.run_id,
            ):
                raise PermissionError("Prepared Shell resource belongs to another Run")
            if (
                frozen.session_id
                and session is not None
                and self._sessions.get(frozen.session_id) is not session
                and invocation_origin is None
            ):
                raise PermissionError("Prepared Shell session has been replaced")
            if history_proof is not None:
                proof = require_run_owned_operations(current).handle_operation_record(
                    history_proof[0]
                )
                if (
                    proof is None
                    or proof.context_id != current.context_id
                    or not isinstance(proof.request.arguments, dict)
                    or ShellInvocationIdentity.model_validate(
                        proof.request.arguments.get("identity")
                    )
                    != history_proof[1]
                ):
                    raise PermissionError("Prepared Shell history source has changed")
            if record_identity is not None:
                live = require_run_owned_operations(current).handle_operation_record(
                    OperationId(frozen.operation_id)
                )
                if (
                    live is None
                    or live.context_id != current.context_id
                    or not isinstance(live.request.arguments, dict)
                    or ShellInvocationIdentity.model_validate(
                        live.request.arguments.get("identity")
                    )
                    != record_identity
                ):
                    raise PermissionError("Prepared Shell invocation has been replaced")
                if invocation_origin is not None and live.origin != invocation_origin:
                    raise PermissionError(
                        "Prepared Shell invocation belongs to another firing"
                    )
            async with current.authorized_execution(
                (requirement,), ownership=(requirement,)
            ):
                handler = {
                    "invocation_cancel": self.shell_invocation_cancel,
                    "invocation_history": self.shell_invocation_history,
                    "invocation_observe": self.shell_invocation_observe,
                    "session_history": self.shell_session_history,
                    "close": self.shell_close,
                }[operation]
                return _JSON_OBJECT_ADAPTER.validate_python(
                    await handler(frozen.model_dump(mode="json"), current)
                )

        return PreparedEffect(
            provider_input=request,
            _execute=execute,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    async def prepare_invocation_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_resource(
            arguments, ctx, operation="invocation_cancel"
        )

    async def prepare_invocation_history(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_resource(
            arguments, ctx, operation="invocation_history"
        )

    async def prepare_invocation_observe(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_resource(
            arguments, ctx, operation="invocation_observe"
        )

    async def prepare_session_history(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_resource(arguments, ctx, operation="session_history")

    async def prepare_close(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return await self._prepare_resource(arguments, ctx, operation="close")

    async def shell_new_session(
        self,
        args: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        await self.open(args, ctx)
        session_id = str(args.get("connect_id") or "")
        if not session_id:
            raise RuntimeError(
                "ShellDriver.shell_new_session: connect_id is required for shell.new_session"
            )
        return {"session_id": session_id}

    async def _open_shell_session(
        self,
        session_id: str,
        context_id: str,
        workdir: Path,
        shared_dir: Path | None,
        owner: ShellLaunchOwner,
        process_boundary: ResolvedProcessBoundary,
        sandbox_profile: SandboxProfile,
        network_egress: NetworkEgressPort | None,
        task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...],
        *,
        filesystem_plan: ExecutionFilesystemPlan,
        launch_directory: FilesystemDirectoryPort,
        task_dotenv: CapturedTaskDotenv,
        initial_operation_id: OperationId | None,
    ) -> None:
        """Start an isolated bash process for *session_id* and return a driver fd.

        The bash subprocess is started eagerly (not lazily) so that kernel-side
        ownership of the process lifetime is established before any sandbox-side
        run() call arrives.
        """
        shell = await self._open_shell_session_port(
            workdir=workdir,
            shared_dir=shared_dir,
            context_id=ContextId(context_id),
            owner=owner,
            process_boundary=process_boundary,
            sandbox_profile=sandbox_profile,
            filesystem_plan=filesystem_plan,
            launch_directory=launch_directory,
            task_dotenv=task_dotenv,
            process_registry=self._process_registry,
            network_egress=network_egress,
            task_session_controlled_routes=task_session_controlled_routes,
            initial_operation_id=initial_operation_id,
        )

        async def _release_driver_session() -> None:
            await self._close_shell_session(session_id)

        self._sessions[session_id] = _ShellSession(
            session_id=session_id,
            context_id=context_id,
            workdir=workdir,
            shared_dir=shared_dir,
            process_boundary=process_boundary,
            sandbox_profile=sandbox_profile,
            filesystem_plan=filesystem_plan,
            shell=shell,
            last_known_cwd=os.path.realpath(str(workdir)),
            release_driver_session=_release_driver_session,
            context_owner=owner
            if not isinstance(owner, StepShellLaunchOwner)
            else None,
        )

    async def open(self, args: dict[str, Any], ctx: StepKernelCtx) -> FDResource:
        arguments = _JSON_OBJECT_ADAPTER.validate_python(args)
        if not arguments.get("connect_id"):
            arguments["connect_id"] = uuid.uuid4().hex
        prepared = await self.prepare_new_session(arguments, ctx)
        try:
            await prepared.invoke(ctx)
        finally:
            prepared.close()
        return self._new_shell_resource(
            str(arguments["connect_id"]), context_id=ctx.context_id
        )

    def _new_shell_resource(self, session_id: str, *, context_id: str) -> ShellResource:
        async def _close_session() -> None:
            await self._close_shell_session(session_id)

        async def _release_shared(run_id: str) -> None:
            await self._release_shared_session(
                context_id=context_id,
                session_id=session_id,
                run_id=run_id,
            )

        return ShellResource(
            session_id=session_id,
            close_session=_close_session,
            release_shared=_release_shared,
        )

    async def _release_shared_session(
        self,
        context_id: str,
        session_id: str,
        run_id: str,
    ) -> None:
        session = self._sessions.get(session_id)
        if session is None or session.context_id != context_id:
            raise RuntimeError(
                "ShellDriver._release_shared_session: Task does not own session; "
                f"context_id={context_id!r}, session_id={session_id!r}"
            )
        await self._close_shell_session(session_id)

    async def _close_shell_session(self, session_id: str) -> None:
        async with self._sessions_lock:
            session = self._sessions.get(session_id)
            if session is None or session.context_owner is None:
                self._released_sessions.setdefault(
                    session_id, "" if session is None else session.context_id
                )
            if session is not None:
                await session.shell.stop()
                self._sessions.pop(session_id)

    async def _reject_revoked_profile(
        self,
        session_id: str,
        *,
        filesystem_plan: ExecutionFilesystemPlan,
    ) -> None:
        """Spend a session identity whose filesystem profile no longer applies.

        Committed File permission facts change the effective
        profile carried by the next request. Comparing it here is what makes a
        revoked workspace unreachable without any component watching a
        revision.

        Callers already hold ``_sessions_lock``.
        """

        profile = filesystem_plan.profile
        session = self._sessions.get(session_id)
        if session is None:
            return
        same_placement = (
            session.filesystem_plan.sources.bindings == filesystem_plan.sources.bindings
            and session.filesystem_plan.bindings == filesystem_plan.bindings
            and session.filesystem_plan.ownership == filesystem_plan.ownership
        )
        if session.sandbox_profile == profile and same_placement:
            return
        if same_placement and _protected_root_change_is_inert(
            session.sandbox_profile, profile
        ):
            # Another Context's storage joined or left the Host's protected
            # set; this session could not write there under either profile.
            session.sandbox_profile = profile
            session.filesystem_plan = filesystem_plan
            return
        changed_fields = tuple(
            name
            for name in SandboxProfile.model_fields
            if getattr(session.sandbox_profile, name) != getattr(profile, name)
        )
        if not same_placement:
            changed_fields = (*changed_fields, "filesystem_placement")
        self._released_sessions.setdefault(session_id, session.context_id)
        await session.shell.stop()
        self._sessions.pop(session_id)
        raise RuntimeError(
            "[ShellDriver] session filesystem profile was revoked: "
            f"session_id={session_id!r}, context_id={session.context_id!r}, "
            f"started_profile={session.sandbox_profile.profile_id!r}, "
            f"changed_fields={changed_fields!r}; the Task "
            "filesystem or permission profile changed after this session "
            "started, so this identity is spent — create a new session"
        )

    def _reject_released_session(
        self, session_id: str, ctx: ShellLaunchContext
    ) -> None:
        if session_id not in self._released_sessions:
            return
        self._require_not_closed(session_id, ctx)
        raise RuntimeError(
            "[ShellDriver] released session cannot be restored: "
            f"session_id={session_id!r}; the "
            "external shell process was stopped, so this identity is spent — "
            "create a new session"
        )

    async def _resolve_identity_resource(
        self,
        ctx: StepKernelCtx,
        *,
        session_id: str,
        workdir: str = "",
    ) -> ShellResource:
        if not session_id:
            raise ValueError("shell operation: session_id is required")
        prepared = await self.prepare_new_session(
            {"connect_id": session_id, "workdir": workdir or None}, ctx
        )
        try:
            await prepared.invoke(ctx)
        finally:
            prepared.close()
        session = self._sessions[session_id]
        if ctx.network_egress is not None:
            session.shell.refresh_network_egress(ctx.network_egress)
        return self._new_shell_resource(session_id, context_id=ctx.context_id)

    async def shell_spawn(
        self, data: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        prepared = await self.prepare_spawn(
            _JSON_OBJECT_ADAPTER.validate_python(data), ctx
        )
        try:
            return _JSON_OBJECT_ADAPTER.validate_python(await prepared.invoke(ctx))
        finally:
            prepared.close()

    async def shell_sudo(
        self, data: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        prepared = await self.prepare_sudo(
            _JSON_OBJECT_ADAPTER.validate_python(data), ctx
        )
        try:
            return _JSON_OBJECT_ADAPTER.validate_python(await prepared.invoke(ctx))
        finally:
            prepared.close()

    async def shell_external(
        self, data: dict[str, object], ctx: StepKernelCtx
    ) -> dict[str, object]:
        prepared = await self.prepare_external(
            _JSON_OBJECT_ADAPTER.validate_python(data), ctx
        )
        try:
            return _JSON_OBJECT_ADAPTER.validate_python(await prepared.invoke(ctx))
        finally:
            prepared.close()

    async def _submit_one_shot_shell_operation(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
        *,
        execution_kind: ShellInvocationExecutionKind,
        launch_intent: _ShellLaunchLease,
    ) -> dict[str, object]:
        operation = execution_kind.value
        raw_command = data.get("command")
        if (
            not isinstance(raw_command, list)
            or not raw_command
            or not all(isinstance(part, str) and part for part in raw_command)
        ):
            raise TypeError(f"shell.{operation}: command must be a non-empty argv list")
        command = tuple(str(part) for part in raw_command)
        raw_timeout = data.get("timeout")
        if raw_timeout is not None and not isinstance(raw_timeout, int):
            raise TypeError(f"shell.{operation}: timeout must be an integer or null")
        timeout = _normalize_invocation_timeout(
            raw_timeout,
            operation=f"shell.{operation}",
        )
        _normalize_justification(
            data.get("justification"),
            operation=f"shell.{operation}",
        )
        raw_cwd = data.get("cwd")
        if raw_cwd is not None and (
            not isinstance(raw_cwd, str) or not Path(raw_cwd).is_absolute()
        ):
            raise ValueError(f"shell.{operation}: cwd must be an absolute path or null")
        cwd = Path(str(raw_cwd or ctx.workdir or ".")).resolve()
        env = self._coerce_env(data.get("env"))
        stdin = self._agent_input_body(data)
        invocation_id = str(data.get("invocation_id") or uuid.uuid4().hex)
        operation_id = OperationId(f"handle:shell:{ctx.context_id}:{invocation_id}")
        identity = ShellInvocationIdentity(
            invocation_id=invocation_id,
            command=command,
            execution_kind=execution_kind,
            execution_boundary=(
                ShellInvocationExecutionBoundary.HOST
                if execution_kind is ShellInvocationExecutionKind.EXTERNAL
                else ShellInvocationExecutionBoundary.TASK_SANDBOX
            ),
        )
        operations = require_run_owned_operations(ctx)
        invocation = _OneShotInvocation(
            invocation_id=invocation_id,
            future=asyncio.get_running_loop().create_future(),
        )
        self._invocations[invocation_id] = _LiveShellInvocation(
            ContextId(str(ctx.context_id)), invocation
        )
        await operations.submit_handle_operation(
            HandleOperationSubmission(
                operation_id=operation_id,
                identity=identity,
                operation="shell.invocation",
                timeout_seconds=None if timeout is None else float(timeout),
            )
        )
        launch_intent.transferred = True
        try:
            self._completions.schedule(
                operation_id,
                lambda: self._complete_one_shot_operation(
                    invocation=invocation,
                    operations=operations,
                    operation_id=operation_id,
                    identity=identity,
                    command=command,
                    cwd=cwd,
                    timeout=timeout,
                    env=env,
                    stdin=stdin,
                    execution_kind=execution_kind,
                    ctx=ctx,
                    launch_intent=launch_intent,
                ),
                run_id=ctx.run_id,
                context_id=ContextId(str(ctx.context_id)),
                on_finished=launch_intent.release,
                settlement=CompletionSettlement(
                    operations=operations,
                    identity=identity,
                    operation="shell.invocation",
                ),
            )
        except BaseException:
            launch_intent.release()
            raise
        return {
            "invocation_id": invocation_id,
            "operation_id": str(operation_id),
            "command": list(command),
        }

    async def _complete_one_shot_operation(
        self,
        *,
        invocation: _OneShotInvocation,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        command: tuple[str, ...],
        cwd: Path,
        timeout: int | None,
        env: dict[str, str | OpaqueSecretRef | dict[str, object]],
        stdin: str | OpaqueSecretRef | dict[str, object] | None,
        execution_kind: ShellInvocationExecutionKind,
        ctx: StepKernelCtx,
        launch_intent: _ShellLaunchLease,
    ) -> None:
        try:
            injected_secrets: frozenset[str] = frozenset()
            process_boundary: ResolvedProcessBoundary | None = None
            writable_roots: tuple[str, ...] = ()
            sandbox_profile: SandboxProfile | None = None
            network: tuple[PermissionRefusal, ...] = ()
            try:
                if invocation.cancel_requested:
                    invocation.future.cancel()
                else:
                    task_dotenv = (
                        await launch_intent.task_environment.capture(
                            ctx,
                            requirements=launch_intent.requirements,
                            ownership=launch_intent.ownership,
                            refusal_aliases=launch_intent.refusal_aliases,
                        )
                        if launch_intent.task_environment is not None
                        else CapturedTaskDotenv(job_text=None, task_text=None)
                    )
                    async with ctx.authorized_execution(
                        launch_intent.requirements,
                        ownership=launch_intent.ownership,
                        refusal_aliases=launch_intent.refusal_aliases,
                        verify=(launch_intent.target,),
                    ) as plan:
                        launch_intent.recheck(ctx)
                        resolved_env, stdin_text, injected_secrets = (
                            self._resolve_secret_injection(
                                env=env,
                                stdin=stdin,
                                op=f"shell.{execution_kind.value}",
                            )
                        )
                        self._invocations[identity.invocation_id] = (
                            _LiveShellInvocation(
                                ContextId(str(ctx.context_id)),
                                invocation,
                                injected_secrets,
                            )
                        )
                        combined_environment = resolved_env or {}
                        port = (
                            self._open_task_shell_process_port
                            if execution_kind is ShellInvocationExecutionKind.SUDO
                            else self._open_external_shell_process_port
                        )
                        if port is None:
                            raise RuntimeError(
                                f"shell.{execution_kind.value}: runtime process port is unavailable"
                            )
                        process = await port(
                            command=command,
                            workdir=Path(ctx.workdir)
                            if ctx.workdir is not None
                            else cwd,
                            cwd=cwd,
                            context_id=ctx.context_id,
                            run_id=ctx.run_id,
                            process_boundary=ctx.process_boundary,
                            sandbox_profile=plan.profile,
                            filesystem_plan=plan,
                            launch_directory=launch_intent.directory,
                            task_dotenv=task_dotenv,
                            shared_dir=ctx.shared_dir,
                            network_egress=ctx.network_egress,
                            task_session_controlled_routes=ctx.task_session_controlled_routes,
                            environment=combined_environment,
                            operation_id=str(operation_id),
                        )
                    invocation.process = process
                    process_boundary = (
                        ctx.process_boundary
                        if execution_kind is ShellInvocationExecutionKind.SUDO
                        else None
                    )
                    if process_boundary is not None:
                        sandbox_profile = ctx.effective_sandbox_profile
                        process_home = ctx.effective_sandbox_profile.process_home
                        writable_roots = tuple(
                            sorted(
                                {
                                    os.path.realpath(str(ctx.workdir or cwd)),
                                    *ctx.effective_sandbox_profile.file_write_roots,
                                    *(
                                        ()
                                        if process_home is None
                                        else (process_home.host_home,)
                                    ),
                                }
                            )
                        )
                    result = await process.result(
                        stdin_text=stdin_text,
                        timeout=None if timeout is None else float(timeout),
                        operation_id=str(operation_id),
                    )
                    network = process.network_refusals
                    if invocation.cancel_requested:
                        # The cancel killed this process and waited for its exit,
                        # so the result it produced is the cancellation's, not
                        # the command's own completion.
                        invocation.future.cancel()
                    else:
                        invocation.future.set_result(result)
            except asyncio.CancelledError:
                if not invocation.future.done():
                    invocation.future.cancel()
                # This coroutine *is* the completion task, so a cancellation it was
                # itself asked for means its Job or owner is going away: recording
                # an outcome below would command exactly the actor the caller
                # cancelled this task to stop commanding.
                if this_completion_was_cancelled():
                    raise
            except Exception as error:
                if not invocation.future.done():
                    invocation.future.set_exception(error)
            await self._record_shell_outcome(
                invocation.future,
                complete=operations.complete_handle_operation,
                operation_id=operation_id,
                identity=identity,
                injected_secrets=injected_secrets,
                network=network if invocation.process is not None else (),
                process_boundary=process_boundary,
                writable_roots=writable_roots,
                sandbox_profile=sandbox_profile,
                cwd=str(cwd),
                # An OS error alone does not prove a canonical File target.
                # Requestability requires the held filesystem identity artifact.
                askable=False,
                timeout_seconds=None if timeout is None else float(timeout),
            )
        finally:
            launch_intent.release()
            self._invocations.pop(identity.invocation_id, None)

    async def shell_invocation_observe(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        """Read a running invocation's partial output without waiting or consuming it.

        Non-blocking, non-consuming counterpart to ``shell_invocation_get``.
        A settled invocation reads only the output retained in its Operation.
        Both streams are read as they stand, for a session invocation and a
        sessionless one alike. Idempotent, so a repeated observation remains
        safe even when the live invocation is already gone.
        """
        session_id = str(data.get("session_id") or "")
        invocation_id = str(data.get("invocation_id") or "")
        if not invocation_id:
            raise ValueError("shell.invocation_observe: invocation_id is required")
        str(getattr(ctx, "run_id", "") or "")
        operations = require_run_owned_operations(ctx)
        record = operations.handle_operation_record(
            OperationId(str(data.get("operation_id") or ""))
        )
        if record is None or record.context_id != ctx.context_id:
            raise RuntimeError("shell.invocation_observe: operation access denied")
        arguments = record.request.arguments
        identity = arguments.get("identity") if isinstance(arguments, dict) else None
        if not isinstance(identity, dict) or (
            identity.get("invocation_id"),
            identity.get("session_id", ""),
        ) != (invocation_id, session_id):
            raise RuntimeError("shell.invocation_observe: operation identity mismatch")
        if not session_id or record.phase is OperationPhase.SETTLED:
            return self._observe_snapshot(invocation_id, record)
        self._require_held_session(session_id, ctx)
        async with self._sessions_lock:
            return self._observe_snapshot(invocation_id, record)

    async def shell_invocation_cancel(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        """End one invocation, and nothing else its session holds.

        A session invocation is ended by its session: taken out of the queue,
        or its process group killed. The session, its state and the invocations
        queued behind it are not touched, and one running inside the session's
        own bash is refused rather than ended by closing the session.
        """
        operation_id = OperationId(str(data.get("operation_id") or ""))
        session_id = str(data.get("session_id") or "")
        invocation_id = str(data.get("invocation_id") or "")
        if not operation_id or not invocation_id:
            raise OperationRefused(
                "shell.invocation_cancel: it needs the invocation to cancel.",
                details={
                    "operation_id": str(operation_id),
                    "session_id": session_id,
                    "invocation_id": invocation_id,
                },
            )
        str(ctx.run_id or "")
        operations = require_run_owned_operations(ctx)
        record = operations.handle_operation_record(operation_id)
        if record is None or record.context_id != ctx.context_id:
            raise RuntimeError(
                "ShellDriver.shell_invocation_cancel: operation access denied; "
                f"operation_id={operation_id!r} context_id={ctx.context_id!r}"
            )
        if record.result is not None or record.error is not None:
            return {"cancelled": False, "invocation_id": invocation_id}
        live = self._invocations.get(invocation_id)
        invocation = None if live is None else live.invocation
        if invocation is None or invocation.completion.done():
            return {"cancelled": False, "invocation_id": invocation_id}
        if session_id:
            if isinstance(record.origin, EventOperationOrigin):
                session = self._sessions.get(session_id)
                shell = (
                    session.shell
                    if session is not None and session.context_owner == record.origin
                    else None
                )
            else:
                shell = self._require_held_session(session_id, ctx).shell
            if shell is None:
                return {"cancelled": False, "invocation_id": invocation_id}
            outcome = await shell.cancel_invocation(invocation.invocation_id)
            if outcome is ShellCancelOutcome.RUNS_IN_SESSION_SHELL:
                raise ShellInvocationRunsInSessionShell(
                    "shell.invocation_cancel: the invocation runs in the "
                    f"session's own bash; session_id={session_id!r} "
                    f"invocation_id={invocation_id!r}"
                )
            return {
                "cancelled": outcome is ShellCancelOutcome.CANCELLED,
                "invocation_id": invocation_id,
            }
        await self._cancel_live_invocation(invocation)
        return {"cancelled": True, "invocation_id": invocation_id}

    @staticmethod
    async def _cancel_live_invocation(invocation: ShellInvocationPort) -> None:
        """Stop one live invocation, whatever shape its handle has.

        A one-shot invocation owns a process it must terminate as well as a
        future, and states that by satisfying `CancellableShellInvocation`; a
        session-spawned handle owns only the future. This is the one place
        that difference is read, so a Job release and the Agent's own
        `cancel()` stop an invocation the same way.
        """

        if isinstance(invocation, CancellableShellInvocation):
            await invocation.cancel()
            return
        if not invocation.completion.done():
            invocation.completion.cancel()

    async def shell_session_history(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        session_id = str(data.get("session_id") or "")
        raw_limit = data.get("limit", _HISTORY_DEFAULT_LIMIT)
        if not isinstance(raw_limit, int):
            raise OperationRefused(
                "shell.session_history: limit must be an integer.",
                details={"limit_type": type(raw_limit).__name__},
            )
        limit = raw_limit
        if not session_id or limit <= 0:
            raise OperationRefused(
                "shell.session_history: it needs a session and a positive limit.",
                details={"session_id": session_id, "limit": limit},
            )
        summaries: list[ShellSessionInvocationSummary] = []
        operations = require_run_owned_operations(ctx)
        for record in operations.handle_operation_records():
            if record.context_id != ctx.context_id:
                continue
            arguments = record.request.arguments
            if not isinstance(arguments, dict):
                continue
            identity = arguments.get("identity")
            if not isinstance(identity, dict):
                continue
            if identity.get("kind") != "shell_invocation":
                continue
            if identity.get("session_id") != session_id:
                continue
            result = record.result.value if record.result is not None else None
            exit_code = (
                result.get("exit_code")
                if isinstance(result, dict) and isinstance(result.get("exit_code"), int)
                else None
            )
            summaries.append(
                ShellSessionInvocationSummary(
                    invocation_id=str(identity.get("invocation_id") or ""),
                    command=tuple(str(part) for part in identity.get("command", [])),
                    status=operation_status_label(record),
                    exit_code=exit_code,
                )
            )
        return _history_payload(list(summaries), limit=limit)

    async def shell_invocation_history(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        session_id = str(data.get("session_id") or "")
        invocation_id = str(data.get("invocation_id") or "")
        raw_limit = data.get("limit", _HISTORY_DEFAULT_LIMIT)
        if not isinstance(raw_limit, int):
            raise OperationRefused(
                "shell.invocation_history: limit must be an integer.",
                details={"limit_type": type(raw_limit).__name__},
            )
        limit = raw_limit
        if limit <= 0:
            raise OperationRefused(
                "shell.invocation_history: limit must be positive.",
                details={"limit": limit},
            )
        operation_id = OperationId(str(data.get("operation_id") or ""))
        operations = require_run_owned_operations(ctx)
        record = operations.handle_operation_record(operation_id)
        str(ctx.run_id or "")
        if record is None or record.context_id != ctx.context_id:
            raise RuntimeError(
                "ShellDriver.shell_invocation_history: operation access denied; "
                f"operation_id={operation_id!r} context_id={ctx.context_id!r}"
            )
        arguments = record.request.arguments
        if not isinstance(arguments, dict):
            raise RuntimeError(
                "ShellDriver.shell_invocation_history: operation arguments are not "
                f"an object; operation_id={operation_id!r} "
                f"arguments_type={type(arguments).__name__!r}"
            )
        identity = arguments.get("identity")
        if not isinstance(identity, dict):
            raise RuntimeError(
                "ShellDriver.shell_invocation_history: operation identity is missing; "
                f"operation_id={operation_id!r} identity_type="
                f"{type(identity).__name__!r}"
            )
        if (
            identity.get("session_id") != session_id
            or identity.get("invocation_id") != invocation_id
        ):
            raise RuntimeError(
                "ShellDriver.shell_invocation_history: operation identity mismatch; "
                f"operation_id={operation_id!r} expected_session_id={session_id!r} "
                f"actual_session_id={identity.get('session_id')!r} "
                f"expected_invocation_id={invocation_id!r} "
                f"actual_invocation_id={identity.get('invocation_id')!r}"
            )
        if record.result is not None:
            result = record.result.value
            if not isinstance(result, dict):
                raise RuntimeError(
                    "ShellDriver.shell_invocation_history: terminal result is not an "
                    f"object; operation_id={operation_id!r} "
                    f"result_type={type(result).__name__!r}"
                )
            order = recorded_order(result.get(OUTPUT_ORDER_KEY))
            if order is None:
                raise ShellOutputOrderNotRecorded(
                    "shell.invocation_history: the committed result holds no "
                    f"output order; operation_id={operation_id!r}"
                )
            return _history_payload(
                list(
                    _all_output_records(
                        ShellOutput(
                            stdout=str(result.get("stdout") or ""),
                            stderr=str(result.get("stderr") or ""),
                            order=order,
                        )
                    )
                ),
                limit=limit,
            )
        if session_id and not isinstance(record.origin, EventOperationOrigin):
            self._require_held_session(session_id, ctx)
        live = self._invocations.get(invocation_id)
        invocation = None if live is None else live.invocation
        if invocation is None:
            return _history_payload([], limit=limit)
        return _history_payload(
            list(_all_output_records(self._output_so_far(invocation_id, invocation))),
            limit=limit,
        )

    def _output_so_far(
        self, invocation_id: str, invocation: ShellInvocationPort
    ) -> ShellOutput:
        """What a live invocation has written, with its injected secrets masked."""

        return redacted_output(
            invocation.output(),
            _injected_secret_replacements(self._invocations[invocation_id].secrets),
        )

    async def open_context(self, context_id: ContextId) -> None:
        await self._completions.open_context(context_id)

    async def release_context(self, context_id: ContextId) -> None:
        try:
            await self._completions.release_context(context_id)
        finally:
            for invocation_id, live in tuple(self._invocations.items()):
                if live.context_id == context_id:
                    self._invocations.pop(invocation_id, None)
            for session_id, session in tuple(self._sessions.items()):
                if session.context_id == str(context_id):
                    await self._close_shell_session(session_id)

    async def shutdown(self) -> None:
        await self._completions.shutdown()
        self._invocations.clear()
        for session_id in tuple(self._sessions):
            await self._close_shell_session(session_id)

    def _schedule_shell_completion(
        self,
        future: asyncio.Future[ShellResult],
        *,
        run_id: RunId,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        injected_secrets: frozenset[str],
        context_id: ContextId,
    ) -> None:
        self._completions.schedule(
            operation_id,
            lambda: self._complete_shell_operation(
                future,
                operations=operations,
                operation_id=operation_id,
                identity=identity,
                injected_secrets=injected_secrets,
            ),
            run_id=run_id,
            context_id=context_id,
            settlement=CompletionSettlement(
                operations=operations,
                identity=identity,
                operation="shell.invocation",
            ),
        )

    async def _complete_shell_operation(
        self,
        future: asyncio.Future[ShellResult],
        *,
        operations: RunOwnedOperationPort,
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        injected_secrets: frozenset[str],
    ) -> None:
        try:
            await self._record_shell_outcome(
                future,
                complete=operations.complete_handle_operation,
                operation_id=operation_id,
                identity=identity,
                injected_secrets=injected_secrets,
            )
        finally:
            self._invocations.pop(identity.invocation_id, None)
            # An invocation that ended without a result still stops collecting
            # refusals: a cancelled or timed-out operation carries an error, and
            # an error carries no canonical refusal to fabricate one from.
            session = self._sessions.get(identity.session_id)
            if session is not None:
                session.shell.close_network_invocation(str(operation_id))

    async def _record_shell_outcome(
        self,
        future: asyncio.Future[ShellResult],
        *,
        complete: Callable[[HandleCompletion], Awaitable[None]],
        operation_id: OperationId,
        identity: ShellInvocationIdentity,
        injected_secrets: frozenset[str],
        network: tuple[PermissionRefusal, ...] | None = None,
        process_boundary: ResolvedProcessBoundary | None = None,
        writable_roots: tuple[str, ...] = (),
        sandbox_profile: SandboxProfile | None = None,
        cwd: str = "",
        askable: bool = True,
        timeout_seconds: float | None = None,
    ) -> None:
        try:
            completed = await await_operation_outcome(future)
        except HandleOperationCancelled:
            await complete(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation="shell.invocation",
                    status=OperationOutcome.CANCELLED,
                    error=SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode("shell_invocation_cancelled"),
                        developer=DeveloperDiagnostic(
                            summary=f"Shell invocation {identity.invocation_id!r} was cancelled"
                        ),
                        agent_sentence=call_outcome_sentence(
                            _shell_call_label(identity, injected_secrets),
                            CallOutcome.CANCELLED,
                        ),
                        details={"invocation_id": identity.invocation_id},
                    ),
                )
            )
            return
        except (subprocess.TimeoutExpired, TimeoutError) as error:
            await complete(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation="shell.invocation",
                    status=OperationOutcome.TIMED_OUT,
                    error=shell_invocation_timed_out(
                        error,
                        call=_shell_call_label(identity, injected_secrets),
                        invocation_id=identity.invocation_id,
                        timeout_seconds=timeout_seconds,
                        injected_secrets=injected_secrets,
                    ),
                )
            )
            return
        except Exception as error:
            await complete(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation="shell.invocation",
                    status=OperationOutcome.FAILED,
                    error=SyscallError(
                        category=SyscallErrorCategory.EXTERNAL,
                        code=SyscallErrorCode("shell_invocation_failed"),
                        developer=DeveloperDiagnostic(
                            summary=(
                                f"Shell invocation {identity.invocation_id!r} failed: "
                                + upstream_error_text(
                                    body=None,
                                    text=str(error),
                                    error_type=type(error).__name__,
                                    credentials=secret_mask(injected_secrets).forms,
                                ).message
                            )
                        ),
                        agent_sentence=call_failure_sentence(
                            _shell_call_label(identity, injected_secrets),
                            upstream_error_text(
                                body=None,
                                text=str(error),
                                error_type=type(error).__name__,
                                credentials=secret_mask(injected_secrets).forms,
                            ).message,
                        ),
                        details={"exception_type": type(error).__name__},
                    ),
                )
            )
            return
        recorded = redacted_output(
            completed.output,
            _injected_secret_replacements(injected_secrets),
        )
        command_result: dict[str, object] = {
            "exit_code": completed.exit_code,
            "stdout": recorded.stdout,
            "stderr": recorded.stderr,
            OUTPUT_ORDER_KEY: committed_order(recorded.order),
        }
        if completed.stdout_overflowed:
            command_result["stdout_overflowed"] = True
        observed = self._augment_with_boundary(
            command_result,
            identity.session_id,
            operation_id=str(operation_id),
            network=network,
            process_boundary=process_boundary,
            writable_roots=writable_roots,
            sandbox_profile=sandbox_profile,
            askable=askable,
            cwd=cwd,
        )
        denial = shell_boundary_denial(observed, invocation_id=identity.invocation_id)
        if denial is not None:
            # The sandbox refused this command and it did not exit 0: a
            # failure, as every other asynchronous Handle reports a refusal,
            # carrying the output.
            await complete(
                HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation="shell.invocation",
                    status=OperationOutcome.FAILED,
                    error=denial,
                )
            )
            return
        # The exit status is the command's own answer, not a failure of the
        # invocation: the Operation succeeds and its result carries exit_code,
        # with the boundary evidence of what was refused along the way.
        await complete(
            HandleCompletionWithResult(
                operation_id=operation_id,
                identity=identity,
                operation="shell.invocation",
                result=SyscallResult(value=observed),
            )
        )

    def _observe_snapshot(
        self, invocation_id: str, record: OperationRecord
    ) -> dict[str, object]:
        live = self._invocations.get(invocation_id)
        if live is None or record.phase is OperationPhase.SETTLED:
            value = (
                record.result.value
                if record.result is not None
                else record.error.details
                if record.error is not None
                else None
            )
            output = value if isinstance(value, dict) else {}
            exit_code = output.get("exit_code")
            # The recorded outcome is the one authority: the same mapping the
            # [Handles] row and get() use states this snapshot.
            return {
                "status": result_state_for_operation_outcome(record.outcome).value,
                "outcome": None if record.outcome is None else record.outcome.value,
                "exit_code": exit_code if isinstance(exit_code, int) else None,
                "stdout_tail": fold_text(
                    str(output.get("stdout") or ""),
                    limit=_OBSERVE_TAIL_CHARS,
                    keep=Keep.END,
                    where=_OBSERVE_WHERE,
                ).text,
                "stderr_tail": fold_text(
                    str(output.get("stderr") or ""),
                    limit=_OBSERVE_TAIL_CHARS,
                    keep=Keep.END,
                    where=_OBSERVE_WHERE,
                ).text,
                "note": "invocation is no longer live; the get method reads its recorded outcome",
            }
        handle = live.invocation
        output = self._output_so_far(invocation_id, handle)
        tails: dict[str, object] = {
            "stdout_tail": fold_text(
                output.stdout,
                limit=_OBSERVE_TAIL_CHARS,
                keep=Keep.END,
                where=_OBSERVE_WHERE,
            ).text,
            "stderr_tail": fold_text(
                output.stderr,
                limit=_OBSERVE_TAIL_CHARS,
                keep=Keep.END,
                where=_OBSERVE_WHERE,
            ).text,
        }
        future = handle.completion
        if not future.done():
            running_as = handle.running_as or ShellRunningAs.NOT_STARTED
            return {
                "status": ResultState.PENDING.value,
                "running_as": running_as.value,
                **tails,
                "note": _RUNNING_NOTES[running_as],
            }
        # The command has ended but its outcome is not recorded yet; only the
        # recorded outcome states how it ended.
        return {
            "status": ResultState.PENDING.value,
            **tails,
            "note": (
                "the command has ended and its outcome is being recorded; "
                "await invocation.get() reads it"
            ),
        }

    async def shell_close(
        self,
        data: dict[str, object],
        ctx: StepKernelCtx,
    ) -> dict[str, object]:
        session_id = str(data.get("session_id") or "")
        if not session_id:
            raise ValueError("shell.close: session_id is required")
        current_run_id = str(getattr(ctx, "run_id", "") or "")
        if not current_run_id:
            raise ValueError("shell.close: run_id is required")
        self._require_held_session(session_id, ctx)
        await self._release_shared_session(
            context_id=ctx.context_id,
            session_id=session_id,
            run_id=current_run_id,
        )
        return {"ok": True, "closed": True, "session_id": session_id}

    async def write(
        self,
        resource: FDResource,
        args: dict[str, Any],
        ctx: StepKernelCtx,
        *,
        expected_session: _ShellSession | None = None,
    ) -> object:
        mode: str = args.get("mode", "")
        if mode in ("record", "get_record"):
            return {
                "exit_code": args.get("exit_code", 0),
                "stdout": args.get("stdout", ""),
                "stderr": args.get("stderr", ""),
            }

        raw_command = args.get("command", "")
        if not isinstance(raw_command, list) or not all(
            isinstance(part, str) for part in raw_command
        ):
            raise TypeError(
                "shell.write: command must be a non-empty list of argv strings"
            )
        command = tuple(raw_command)
        if not command:
            raise ValueError("shell.write: command argv must not be empty")
        self._validate_session_command(command)

        async with self._sessions_lock:
            shell_resource = resource if isinstance(resource, ShellResource) else None
            session_id = shell_resource.session_id if shell_resource is not None else ""
            if mode == "spawn" and (
                expected_session is None
                or self._sessions.get(session_id) is not expected_session
            ):
                raise PermissionError(
                    "Shell command requires its prepared live session"
                )
            shell = self._shell(session_id)
            if shell is None:
                return {"ok": True}

            timeout_raw = args.get("timeout")
            if timeout_raw is not None and not isinstance(timeout_raw, int):
                raise TypeError("shell.write: timeout must be an integer or null")
            timeout_int = _normalize_invocation_timeout(
                timeout_raw,
                operation="shell.write",
            )
            if mode == "spawn":
                invocation_id = str(args.get("invocation_id") or uuid.uuid4().hex)
                operation_id = OperationId(
                    f"handle:shell:{ctx.context_id}:{invocation_id}"
                )
                operations = require_run_owned_operations(ctx)
                identity = ShellInvocationIdentity(
                    invocation_id=invocation_id,
                    session_id=session_id,
                    command=command,
                )

                async def record_before_release() -> None:
                    await operations.submit_handle_operation(
                        HandleOperationSubmission(
                            operation_id=operation_id,
                            identity=identity,
                            operation="shell.invocation",
                            timeout_seconds=(
                                None if timeout_int is None else float(timeout_int)
                            ),
                        )
                    )

                handle, injected_secrets = await self._launch_persistent_invocation(
                    shell,
                    identity=identity,
                    operation_id=operation_id,
                    timeout=timeout_int,
                    env=self._coerce_env(args.get("env")),
                    stdin=self._agent_input_body(args),
                    network_egress=ctx.network_egress,
                    before_release=record_before_release,
                )
                self._invocations[invocation_id] = _LiveShellInvocation(
                    ContextId(str(ctx.context_id)), handle, injected_secrets
                )
                owning_context_id = ContextId(str(ctx.context_id))
                self._completions.register_context_work(
                    operation_id,
                    run_id=ctx.run_id,
                    context_id=owning_context_id,
                    close=partial(self._cancel_live_invocation, handle),
                )
                handle.completion.add_done_callback(
                    lambda future: self._schedule_shell_completion(
                        future,
                        run_id=ctx.run_id,
                        operations=operations,
                        operation_id=operation_id,
                        identity=identity,
                        injected_secrets=injected_secrets,
                        context_id=owning_context_id,
                    )
                )
                return {
                    "invocation_id": invocation_id,
                    "operation_id": str(operation_id),
                }

            # Default: run command and await result.
            if timeout_int is None:
                raise ValueError(
                    "shell.write: timeout=null is only supported for spawn mode"
                )
            run_operation_id = str(ctx.operation_id)
            if ctx.network_egress is not None:
                shell.refresh_network_egress(ctx.network_egress)
            shell.begin_network_invocation(run_operation_id)
            try:
                run_result = await asyncio.wait_for(
                    shell.execute(command, timeout_int), timeout=float(timeout_int)
                )
            except TimeoutError:
                raise TimeoutError(
                    f"shell command timed out after {timeout_int}s — "
                    f"use session.spawn() for long-running commands: {list(command)!r}"
                ) from None
            except subprocess.TimeoutExpired:
                raise TimeoutError(
                    f"shell command timed out after {timeout_int}s — "
                    f"use session.spawn() for long-running commands: {list(command)!r}"
                ) from None
            return self._augment_with_boundary(
                {
                    "exit_code": run_result.exit_code,
                    "stdout": run_result.stdout,
                    "stderr": run_result.stderr,
                },
                session_id,
                operation_id=run_operation_id,
            )

    def _validate_session_command(self, command: tuple[str, ...]) -> None:
        if any(
            command[index : index + 3]
            in (("uv", "pip", "install"), ("uv", "pip", "uninstall"))
            for index in range(len(command) - 2)
        ):
            raise ShellCommandBlocked(
                instead=(
                    "Use me.packages to install or remove Python distributions "
                    "in this Task environment"
                )
            )
        reject_secret_placeholders(command, sink="shell.command")
        blocked = _matched_blocklist_rule(command, self._blocklist)
        if blocked is not None:
            raise ShellCommandBlocked(rule=blocked)

    async def _launch_persistent_invocation(
        self,
        shell: PersistentShellPort,
        *,
        identity: ShellInvocationIdentity,
        operation_id: OperationId,
        timeout: int | None,
        env: dict[str, str | OpaqueSecretRef | dict[str, object]],
        stdin: str | OpaqueSecretRef | dict[str, object] | None,
        network_egress: NetworkEgressPort | None,
        before_release: ShellReleaseFence | None,
    ) -> tuple[ShellInvocationPort, frozenset[str]]:
        resolved_env, stdin_text, injected_secrets = self._resolve_secret_injection(
            env=env, stdin=stdin, op="shell.spawn"
        )
        if network_egress is not None:
            shell.refresh_network_egress(network_egress)

        async def release() -> None:
            if before_release is not None:
                await before_release()
            shell.begin_network_invocation(str(operation_id))

        try:
            invocation = await shell.spawn_with_env(
                identity.command,
                timeout,
                env=resolved_env or None,
                stdin_text=stdin_text,
                before_release=release if before_release is not None else None,
            )
        except Exception as error:
            raise SecretMaskedError(error, secret_mask(injected_secrets)) from None
        return invocation, injected_secrets

    def _resolve_secret_injection(
        self,
        *,
        env: dict[str, str | OpaqueSecretRef | dict[str, object]],
        stdin: str | OpaqueSecretRef | dict[str, object] | None,
        op: str,
    ) -> tuple[dict[str, str] | None, str | None, frozenset[str]]:
        """The environment and stdin text a command starts with.

        The Host boundary has already filled every reference the call's
        contract declares, so the filled copy is read here and the values it
        filled are returned for masking the command's output. A plain ``str``
        passes through as it is. A reference still present means the call did
        not cross the boundary, which fails closed.

        Returns ``(env, stdin_text, injected_values)``. Neither ever goes on argv.
        """
        filled = filled_arguments()
        if filled is not None:
            env = self._coerce_env(filled.get("env"))
            stdin = self._agent_input_body(filled)
        if contains_secret_reference((env, stdin)):
            raise RuntimeError(
                f"{op}: a secret reference reached the shell unfilled; "
                "the boundary fills a declared secret input before the call runs"
            )
        stdin_text: str | None = None
        if stdin is not None:
            if not isinstance(stdin, str):
                raise OperationRefused(
                    f"{op}: stdin must be text or an OpaqueSecretRef.",
                    details={"stdin_type": type(stdin).__name__},
                )
            stdin_text = stdin
        resolved_env = (
            {key: value for key, value in env.items() if isinstance(value, str)}
            if env
            else None
        )
        return resolved_env, stdin_text, frozenset(boundary_credentials())

    @staticmethod
    def _coerce_secret_arg(
        raw: object,
    ) -> str | OpaqueSecretRef | dict[str, object] | None:
        if raw is None or isinstance(raw, str | OpaqueSecretRef):
            return raw
        if isinstance(raw, dict):
            return {str(key): value for key, value in raw.items()}
        raise ValueError("shell: secret fields must be OpaqueSecretRef or dict")

    @staticmethod
    def _agent_input_body(
        payload: Mapping[str, object],
    ) -> str | OpaqueSecretRef | dict[str, object] | None:
        """Read the Agent-facing spawn/sudo/external ``input`` body from a payload."""
        return ShellDriver._coerce_secret_arg(payload.get("input"))

    @staticmethod
    def _coerce_env(
        raw: object,
    ) -> dict[str, str | OpaqueSecretRef | dict[str, object]]:
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise ValueError("shell: env must be a dict")
        coerced: dict[str, str | OpaqueSecretRef | dict[str, object]] = {}
        for key, value in raw.items():
            secret_arg = ShellDriver._coerce_secret_arg(value)
            if secret_arg is None:
                raise ValueError("shell: env values must be non-null")
            coerced[str(key)] = secret_arg
        return coerced

    @staticmethod
    def _secret_names(values: tuple[object, ...]) -> set[str]:
        names: set[str] = set()
        for value in values:
            if isinstance(value, OpaqueSecretRef):
                names.add(value.name)
            elif isinstance(value, dict):
                if value.get("kind") == "opaque_secret_ref" and isinstance(
                    value.get("name"), str
                ):
                    name = value.get("name")
                    if isinstance(name, str):
                        names.add(name)
        return names

    async def close(self, resource: ShellResource, ctx: StepKernelCtx) -> None:
        """Stop the external session once the closing Task is proven to own it."""
        current_run_id = str(getattr(ctx, "run_id", "") or "")
        if current_run_id:
            await resource.release_shared(current_run_id)
        return None
