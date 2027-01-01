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
#   await invocation → plain dict with {'exit_code', 'stdout', 'stderr', ...}
#     use keys, not object attributes.
#     invocation.done / invocation.status for non-blocking status introspection.
#
# One command is one kernel operation, and its record holds the command's end.
# The runtime runs the command's Handle work; this driver keeps only the live
# sessions and the processes that run now.
# Handle design:
#   ShellSessionHandle and ShellInvocationHandle are pure Pydantic value objects (BaseHandle subclasses).
#   No _ctx / _fd / _proc / _shell_ref fields.  Context is obtained at call time
#   via get_sandbox_ctx(); fds are looked up / registered via sandbox_ctx helpers.
#   This makes both handles fully cloudpickle-safe across TaskNamespaceSnapshot round-trips.
"""

import asyncio
import collections
import os
import subprocess
import time
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePath
from typing import ClassVar, NamedTuple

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
from perdura.abi.execution.handle_work import (
    HandleWork,
    HandleWorkCancellation,
    HandleWorkFailed,
    HandleWorkResult,
    PreparedHandleWork,
    handle_token,
)
from perdura.abi.execution.held_grant import HeldObservation, grant_held_resource
from perdura.abi.execution.network import (
    NetworkEgressPort,
)
from perdura.abi.execution.operation_identity import OperationId
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.execution.process_environment import require_caller_environment_names
from perdura.abi.execution.run_owned_operations import (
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
    PROTECTED_LOGIN_TOOLS,
    command_runs_any_code,
    inline_program,
    path_is_protected,
    secret_stdin_digest,
    stdin_digest,
)
from perdura.abi.execution.syscall import (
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
from perdura.abi.plugin.access_level import AccessScope
from perdura.abi.plugin.host_ports import (
    ContextExecutionRegistrarSource,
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
    ExecutionEnvironmentPermissionObject,
    FilesystemRefusalAliases,
    PermissionLevel,
    PermissionRequirement,
    RuntimeResourcePermissionObject,
)
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.resource_driver import (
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
    AgentShellLaunchOwner,
    BoundedShellCapture,
    ContextShellLaunchOwner,
    ObservedShellInvocation,
    OneShotShellProcessPort,
    OpenOneShotShellProcessPort,
    OpenPersistentShellSessionPort,
    PersistentShellPort,
    ShellBoundaryViolationDetector,
    ShellCancelOutcome,
    ShellCommandOutcomeUnknown,
    ShellExecutionEnvironmentPort,
    ShellInvocationPort,
    ShellLaunchContext,
    ShellLaunchOwner,
    ShellReceiverReleaseUncertain,
    ShellReleaseFence,
    ShellRunningAs,
    SubscriptionShellOutcome,
)
from perdura.abi.plugin.upstream_error import upstream_error_text
from perdura.abi.tool.async_result import (
    AsyncResultMixin,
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
    ShellInvocationExecutionBoundary,
    ShellInvocationExecutionKind,
    ShellInvocationIdentity,
)
from perdura.abi.tool.handle_status import HandleIdentityKind, ResultState, SessionState
from perdura.abi.tool.observe import agent_observe
from perdura.abi.tool.registration import builtin_handle, builtin_tool
from perdura.abi.tool.released_call import ReleasedCall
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
from perdura.primitive.identities import ContextId, SecretName
from perdura.primitive.text import Keep, fold_text, whole_at
from perdura.primitive.text_redaction import redact_exact_object, redact_exact_text
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, TypeAdapter
from returns.result import Failure

_JSON_OBJECT_ADAPTER = TypeAdapter(JsonObject)
# Max characters returned per stream by observe(); bounds the live-output tail.
_OBSERVE_TAIL_CHARS = 4000

# How many records either history() returns when the call names no limit: its
# most recent ones. The signatures, the kernel operations and the descriptions
# all read it.
_HISTORY_DEFAULT_LIMIT = 50

# Replacement token substituted for any injected plaintext secret value that a
# command echoes into stdout/stderr before the output returns to the agent.
# Best-effort, not cryptographic: an agent that deliberately re-encodes the value
# (e.g. base64, per-character) can defeat this masking. Process isolation (host
# subprocess vs. agent sandbox) is the primary invisibility floor; this masks the
# accidental echo path on top of it.
_REDACTED_OUTPUT_MARK = "[redacted-secret]"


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
    request: "ShellInvocationArguments", injected_secrets: frozenset[str]
) -> str:
    """`shell.spawn(command=[...])` with this invocation's injected secrets masked."""

    masked = redact_exact_object(
        list(request.command), _injected_secret_replacements(injected_secrets)
    )
    operation = request.operation
    return call_label(operation, {"command": masked}) or operation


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
    """A command form this Task environment has another way for; it did not run."""

    def __init__(self, instead: str) -> None:
        self.instead = instead
        super().__init__(instead)

    @property
    def agent_sentence(self) -> str:
        return f"This command did not run. {self.instead}."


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
            "output lines arrived in. Read its stdout and stderr with await invocation."
        )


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

    def __init__(
        self, error: SyscallError, operation_id: OperationId | None = None
    ) -> None:
        super().__init__(error)
        self.operation_id = operation_id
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
class ShellInvocationHandle(CancellableMixin, AsyncResultMixin, BaseHandle):
    """Handle to a background shell command.

    Pure Pydantic value object.  No _proc / _shell_ref fields — the kernel-side
    process is managed by ShellDriver.  Context is obtained at call time via
    get_sandbox_ctx(); the handle carries the live session fd.

    ``await shell_invocation`` waits for the terminal result; use
    shell_invocation.observe() for non-blocking status checks while the
    invocation is running.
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
        tier=HandleDisclosureTier.CHAIN,
        description=(
            "Observe, cancel, and await one shell invocation. await invocation "
            "returns a dict: result['exit_code'], result['stdout'], "
            "result['stderr']; read exit_code and stderr before interpreting "
            "empty stdout. When the sandbox refused something along the way, "
            "result['refusals'] lists what. A command that met a permission "
            "refusal and exited non-zero raises ShellBoundaryDenied, an "
            "OperationFailed that keeps its output and permission_refusals."
        ),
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
                gist=ToolGist.VALUE,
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
                        "the terminal result, which is still read with await invocation. "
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
        # history() and a subscription's card read; await returns the
        # command's outcome and what was refused along the way.
        outcome = {str(key): value for key, value in committed.items()}
        return shell_command_result(outcome).model_dump(
            mode="json", exclude_defaults=True
        )

    async def _await_result(self) -> dict[str, object]:
        """The terminal command result, or the boundary's refusal raised.

        A command that exited 0 returns, with what the boundary refused along
        the way in ``refusals``. One that met a refusal and exited otherwise
        raises ``ShellBoundaryDenied``, whose fields retain its output and
        canonical permission refusals.
        """

        try:
            committed = await read_async_result(
                self, operation_id=str(self.operation_id)
            )
        except OperationFailed as failure:
            if failure.error.code == SHELL_BOUNDARY_DENIED:
                raise ShellBoundaryDenied(failure.error, self.operation_id) from failure
            raise
        return ShellInvocationHandle.result_value(committed)

    class observe(HandleTool):
        """Observe the running command's partial stdout/stderr stream.

        Thin shell over the ``shell.invocation_observe`` kernel op: non-blocking and
        non-consuming, so it can be called repeatedly while the command runs.
        The terminal result is still read by awaiting the invocation.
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
                description=(
                    "shell.spawn in this session: its cwd and environment, one "
                    f"command at a time, with {DEFAULT_SHELL_TIMEOUT_SECONDS} seconds "
                    "by default and timeout=None for no limit. An executable, and any command given "
                    "env or input, runs in its own process group (timeout counts "
                    "from start and ends only this invocation, leaving the "
                    "session and queued commands untouched); a builtin or "
                    "function (cd, export, source) given neither runs in the "
                    "session's own bash so it can change the session, and its "
                    "timeout settles the Handle without stopping it. env sets "
                    "per-invocation subprocess environment variables and input "
                    "feeds stdin, resolving secret references without ever "
                    "placing them on argv. After set -e or set -u, a failure "
                    "inside a sourced script, eval, or function ends the "
                    "session; any other failing command only reports its exit code."
                ),
                signature=(
                    f"def spawn({SHELL_SPAWN_PARAMETERS}) -> ShellInvocationHandle"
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
                "timeout": parsed_args.get("timeout", DEFAULT_SHELL_TIMEOUT_SECONDS),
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
            "Open a persistent bash session of your own: its cwd and "
            "environment last as long as you keep the Handle, and it runs "
            "beside other sessions. session.spawn takes shell.spawn's "
            "arguments; session.close() ends it. It is also closed, with its "
            "processes, when this Agent's code has been idle past its limit."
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


@builtin_tool(module="shell")
class ShellSpawnTool(Tool):
    """Run one command in this Agent's default session."""

    contract = tool_contract(
        name="spawn",
        availability=WORKERS_ONLY,
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"shell.spawn"}),
        ),
        description=(
            "Run argv as it is, with no shell expansion; use ['bash', '-lc', "
            "...] for shell syntax. await the Handle for result['exit_code'], "
            "['stdout'], ['stderr']; an outcome nothing awaits arrives as a "
            "new input, and observe() shows output so far. Commands run one at "
            "a time in a default session that ends with the CodeRun; keep a "
            "new_session() Handle to carry cd or export further, or to run "
            "commands concurrently. timeout is seconds and ends only this command, "
            "None for no deadline. input feeds stdin (a multi-line script is "
            "input='''...'''). env and input accept secret references, "
            "masked in the output. A command here never opens a protected key "
            "or credential file; shell.external runs one that needs it."
        ),
        signature=f"shell.spawn({SHELL_SPAWN_PARAMETERS}) -> ShellInvocationHandle",
        tier=ToolTier.SIGNED,
        call_kind=ToolCallKind.HANDLE_FACTORY,
        return_kind=ToolReturnKind.ASYNC_HANDLE,
        gist=ToolGist.VALUE,
        handle_type="ShellInvocationHandle",
        effect=ToolEffect.MUTATE,
        result_authority=MessageAuthority.RUNTIME,
        secret_inputs=SHELL_SPAWN_SECRET_INPUTS,
        released_as=(
            ReleasedCall(name="shell.session.spawn", without={"session_id": ""}),
        ),
    )

    def setup(self, ctx: ISandboxCtx) -> None:
        self._ctx = ctx

    async def __call__(
        self,
        command: list[str],
        timeout: int | None = DEFAULT_SHELL_TIMEOUT_SECONDS,
        env: dict[str, str | OpaqueSecretRef] | None = None,
        input: str | OpaqueSecretRef | None = None,
    ) -> ShellInvocationHandle:
        call = bind_shell_spawn(
            {"command": command, "timeout": timeout, "env": env, "input": input}
        )
        result = _validated_json_object(
            await self._ctx.sys_call(
                "shell.spawn",
                {
                    "workdir": self._ctx.workdir,
                    "command": list(call.command),
                    "timeout": call.timeout,
                    "env": dict(call.env),
                    "input": call.input,
                },
            ),
            op_name="shell.spawn",
        )
        return ShellInvocationHandle(
            operation_id=OperationId(str(result.get("operation_id") or "")),
            invocation_id=str(result.get("invocation_id") or ""),
            command=call.command,
            session_id=str(result.get("session_id") or ""),
        )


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
        call = bind_shell_spawn(
            {"command": command, "timeout": timeout, "env": env, "input": input}
        )
        result = await self._ctx.sys_call(
            f"shell.{self.operation}",
            {
                "command": command,
                "justification": reason,
                "timeout": call.timeout,
                "cwd": cwd,
                "env": dict(call.env),
                "input": call.input,
            },
        )
        return _one_shot_handle(
            result,
            operation=self.operation,
            execution_kind=self.execution_kind,
        )


@builtin_tool(module="shell")
class ShellSudoTool(_OneShotShellTool):
    """Run one approved command under the Task's current sandbox setting."""

    operation = "sudo"
    execution_kind = ShellInvocationExecutionKind.SUDO
    contract = tool_contract(
        name="sudo",
        execution=CallableExecutionSpec(
            kind=CallableExecutionKind.KERNEL_CALL,
            kernel_ops=frozenset({"shell.sudo"}),
        ),
        description=(
            "Run one exact argv in the sandbox, after Permission approval; "
            "justification is required. It runs as root only when the Host "
            "does, and otherwise has no more rights than shell.spawn. There is "
            "no session and no interactive terminal. timeout is seconds, None "
            "for no deadline."
        ),
        signature=(
            "shell.sudo(command: list[str], justification: str, "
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
            "Run one exact argv outside the sandbox, as the Host's own "
            "account, after Permission approval; justification is required. "
            "Only for a command that cannot run inside it, such as one that "
            "builds its own sandbox, a system-level operation, or "
            f"{', '.join(PROTECTED_LOGIN_TOOLS[:-1])} or {PROTECTED_LOGIN_TOOLS[-1]} "
            "with the login of this computer: name the credential file it reads in justification. Otherwise as shell.sudo."
        ),
        signature=(
            "shell.external(command: list[str], justification: str, "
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


# ── ShellDriver — the live sessions and the commands that run now ─────────────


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

    The Agent-side ShellSessionHandle is an identity only; the shell, its cwd
    and the sandbox boundary it was started under live here.
    """

    session_id: str
    context_id: str
    workdir: Path
    process_boundary: ResolvedProcessBoundary
    sandbox_profile: SandboxProfile
    filesystem_plan: ExecutionFilesystemPlan
    shell: PersistentShellPort
    context_owner: ContextShellLaunchOwner | None


def _writable_roots(workdir: Path, profile: SandboxProfile) -> tuple[str, ...]:
    """In-sandbox writable roots exactly as the effective profile states them.

    The profile already carries every logical destination the Task filesystem
    projection produced. The Host home is one of them when the profile presents
    it as a copy-on-write view: a write there succeeds and reaches only
    Task-private bytes, so an Agent told otherwise would be told something false.
    """

    home = profile.process_home
    return tuple(
        sorted(
            {
                os.path.realpath(str(workdir)),
                *profile.file_write_roots,
                *(() if home is None else (home.host_home,)),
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


def _profile_protected_judgement(profile: SandboxProfile) -> Callable[[str], bool]:
    """Whether a path the profile hides is a protected key or credential path."""

    home = Path.home()

    def protected(path: str) -> bool:
        return sandbox_profile_excludes_path(profile, path=path, op="read") and (
            path in profile.file_excluded_files
            or path_is_protected(PurePath(path), home=home, instance_private_root=None)
        )

    return protected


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


class ShellInvocationArguments(ShellSpawnArguments):
    """One command, whichever of the shell calls asked for it.

    A session gives it a cwd and an environment. ``shell.sudo`` and
    ``shell.external`` name no session and run in ``workdir``.
    """

    kind: ShellInvocationExecutionKind = ShellInvocationExecutionKind.PERSISTENT_SESSION
    session_id: str = ""
    workdir: str = ""
    justification: str = ""

    @property
    def operation(self) -> str:
        if self.kind is ShellInvocationExecutionKind.PERSISTENT_SESSION:
            return "shell.spawn"
        return f"shell.{self.kind.value}"


class _OneShotInput(NamedTuple):
    """What a one-shot command reads or runs, for its leaving and its card."""

    digest: str | None
    script: CommandScript | None
    secret: SecretName | None


def _one_shot_input(request: ShellInvocationArguments) -> _OneShotInput:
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


@dataclass(frozen=True)
class _RunningCommand:
    """A command the runtime is running, for the calls that read or end it."""

    operation_id: OperationId
    request: ShellInvocationArguments
    written: Callable[[], ShellOutput]
    secrets: frozenset[str] = field(repr=False)
    # Only a command of a session has these; sudo and external run alone.
    placed: tuple[_ShellSession, ShellInvocationPort] | None = None

    def output(self) -> ShellOutput:
        """What the command has written, with its injected secrets masked."""

        return redacted_output(
            self.written(), _injected_secret_replacements(self.secrets)
        )

    @property
    def running_as(self) -> ShellRunningAs | None:
        """Where the command is; ``None`` once it ended."""

        if self.placed is None:
            return ShellRunningAs.PROCESS_GROUP
        return self.placed[1].running_as


class _CommandCancelled(Exception):
    """The session ended this command alone, as its cancel asked."""


@dataclass(frozen=True)
class _ShellLaunch:
    """The held directory and task environment a shell process starts from."""

    target: FilesystemTargetPort
    directory: FilesystemDirectoryPort
    task_environment: PreparedTaskEnvironmentPort | None
    requirements: tuple[PermissionRequirement, ...]
    ownership: tuple[PermissionRequirement, ...]
    refusal_aliases: FilesystemRefusalAliases
    # Refuses a start whose execution principal is no longer the granted one.
    require_principal: Callable[[ShellLaunchContext], None]

    @asynccontextmanager
    async def admitted(
        self, ctx: ShellLaunchContext
    ) -> AsyncIterator[tuple[ExecutionFilesystemPlan, CapturedTaskDotenv]]:
        """The filesystem plan and dotenv, while the held sources are current."""

        dotenv = CapturedTaskDotenv(job_text=None, task_text=None)
        if self.task_environment is not None:
            dotenv = await self.task_environment.capture(
                ctx,
                requirements=self.requirements,
                ownership=self.ownership,
                refusal_aliases=self.refusal_aliases,
            )
        async with ctx.authorized_execution(
            self.requirements,
            ownership=self.ownership,
            refusal_aliases=self.refusal_aliases,
            verify=(self.target,),
        ) as plan:
            self.directory.require_current()
            if self.task_environment is not None:
                self.task_environment.require_current()
            self.require_principal(ctx)
            yield plan, dotenv

    def close(self) -> None:
        if self.task_environment is not None:
            self.task_environment.close()
        self.directory.close()
        self.target.close()


class PreparedShellSession(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connect_id: str = Field(min_length=1)
    workdir: str | None = None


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


class ShellSessionCall(BaseModel):
    """A call on an open session, or on what a closed one ran."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    session_id: str = Field(min_length=1)
    limit: int = Field(default=_HISTORY_DEFAULT_LIMIT, gt=0)


class ShellInvocationCall(BaseModel):
    """A call on one command; its Operation is the command's identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: OperationId = Field(min_length=1)
    invocation_id: str = ""
    limit: int = Field(default=_HISTORY_DEFAULT_LIMIT, gt=0)


def _call_of_a_handle[Call: BaseModel](
    model: type[Call], arguments: JsonObject
) -> Call:
    """The part of a Handle's call that decides; it also sends what it shows."""

    return model.model_validate(
        {name: value for name, value in arguments.items() if name in model.model_fields}
    )


_COMMAND_OPERATIONS = frozenset({"shell.spawn", "shell.sudo", "shell.external"})


def _command_record(ctx: StepKernelCtx, operation_id: OperationId) -> OperationRecord:
    """The recorded shell command of this Context, whichever code started it."""

    record = require_run_owned_operations(ctx).handle_operation_record(operation_id)
    if (
        record is None
        or record.context_id != ctx.context_id
        or record.request.name not in _COMMAND_OPERATIONS
    ):
        raise PermissionError("Shell invocation belongs to another Context")
    return record


def _session_records(
    ctx: StepKernelCtx, session_id: str
) -> Iterator[tuple[OperationRecord, JsonObject]]:
    """Every recorded command of this Context that named the session."""

    for record in require_run_owned_operations(ctx).handle_operation_records():
        arguments = record.request.arguments
        if (
            record.context_id == ctx.context_id
            and record.request.name == "shell.spawn"
            and isinstance(arguments, dict)
            and arguments.get("session_id") == session_id
        ):
            yield record, arguments


def _tails(stdout: str, stderr: str) -> dict[str, object]:
    return {
        f"{name}_tail": fold_text(
            text, limit=_OBSERVE_TAIL_CHARS, keep=Keep.END, where=_OBSERVE_WHERE
        ).text
        for name, text in (("stdout", stdout), ("stderr", stderr))
    }


def _filled_inputs(
    request: ShellSpawnArguments,
) -> tuple[dict[str, str], str | None, frozenset[str]]:
    """The environment, the stdin text and the secrets a command starts with.

    The Host boundary has already filled every reference the call's contract
    declares. A reference still present means the call did not cross the
    boundary, which fails closed. Neither ever goes on argv.
    """

    filled = filled_arguments()
    env: object = dict(request.env) if filled is None else filled.get("env") or {}
    stdin: object = request.input if filled is None else filled.get("input")
    if contains_secret_reference((env, stdin)):
        raise RuntimeError(
            "shell: a secret reference reached the shell unfilled; "
            "the boundary fills a declared secret input before the call runs"
        )
    return (
        _ENVIRONMENT.validate_python(env),
        _STDIN.validate_python(stdin),
        frozenset(boundary_credentials()),
    )


_ENVIRONMENT = TypeAdapter(dict[str, str])
_STDIN: TypeAdapter[str | None] = TypeAdapter(str | None)


class ShellDriver(ResourceDriver):
    resource_type = "shell"

    def __init__(
        self,
        *,
        process_registry: object | None = None,
        open_shell_session: OpenPersistentShellSessionPort,
        execution_environment: ShellExecutionEnvironmentPort,
        boundary_violation_detector: ShellBoundaryViolationDetector,
        open_task_shell_process: OpenOneShotShellProcessPort | None = None,
        open_external_shell_process: OpenOneShotShellProcessPort | None = None,
    ) -> None:
        self._process_registry = process_registry
        self._open_shell_session_port = open_shell_session
        self._execution_environment = execution_environment
        self._detect_boundary_violation = boundary_violation_detector
        self._open_task_shell_process_port = open_task_shell_process
        self._open_external_shell_process_port = open_external_shell_process
        # Host-side shell session pool: session_id → authoritative session record.
        self._sessions: dict[str, _ShellSession] = {}
        # Session identities this driver stopped, with the Context that held
        # each. A stopped identity is never rebuilt: the external bash process,
        # its cwd and its exported environment are gone, so a fresh process
        # under the old name would hand the Agent a different resource wearing
        # the same identity. Scoped to this driver instance, exactly like
        # _sessions, so a host restart still admits the reconnect path.
        self._released_sessions: dict[str, str] = {}
        # Each Context's default session identity, for shell.spawn.
        self._default_sessions: dict[str, str] = {}
        # The commands that run now, by their Operation.
        self._running: dict[OperationId, _RunningCommand] = {}
        self._sessions_lock = asyncio.Lock()

    def _default_session_id(self, context_id: str) -> str:
        """The default session's identity; a closed or failed one is replaced."""
        current = self._default_sessions.get(context_id)
        live = None if current is None else self._sessions.get(current)
        if (
            current is None
            or current in self._released_sessions
            or (live is not None and live.shell.failed)
        ):
            current = self._default_sessions[context_id] = uuid.uuid4().hex
        return current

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

    def shell_session_is_owned(self, *, context_id: str, session_id: str) -> bool:
        session = self._sessions.get(session_id)
        return (
            session is not None
            and session.context_owner is None
            and session.context_id == context_id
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

    def held_by(self, *, context_id: ContextId) -> tuple[HeldResource, ...]:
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
        self, resource: HeldResource, *, context_id: ContextId
    ) -> None:
        """Close one shell session `held_by` returned for the same Context."""

        session_id = str(dict(resource.identity)["session_id"])
        if not self.shell_session_is_owned(
            context_id=str(context_id), session_id=session_id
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

    def _boundary_evidence(
        self,
        result: ShellResult,
        *,
        process_boundary: ResolvedProcessBoundary,
        profile: SandboxProfile,
        writable_roots: tuple[str, ...],
        cwd: str,
    ) -> dict[str, object]:
        """What the File boundary refused while the command ran, read-only.

        A transport observation (a reset connection, a proxy's 403) is never
        read here: a network refusal is the authority's own and arrives
        structured.
        """

        read_allowed, home_miss = self._private_home_shell_judgement(profile)
        return (
            self._detect_boundary_violation(
                exit_code=result.exit_code,
                stderr=result.stderr,
                writable_roots=writable_roots,
                cwd=os.path.realpath(cwd),
                process_boundary=process_boundary,
                readable_roots=(),
                withheld_roots=_withheld_roots(profile),
                home_miss=home_miss,
                read_allowed=read_allowed,
                withheld=_profile_withheld_judgement(profile),
                system_path=_profile_system_path_judgement(profile),
                protected=_profile_protected_judgement(profile),
                credential_files=profile.file_excluded_files,
                stdout=result.stdout,
            )
            or {}
        )

    @classmethod
    def operation_declarations(
        cls,
    ) -> tuple[KernelOperationRegistration, ...]:
        # Runtime-owned shells and processes: a spawn returns, and a close or
        # cancel stops a local process.
        return tuple(
            kernel_op(
                name,
                prepare,
                ceiling=SyscallCeiling.LOCAL,
                prepare=KernelPreparationBinding(prepare, owner_type=cls),
            )
            for name, prepare in (
                ("shell.new_session", cls.prepare_new_session),
                ("shell.spawn", cls.prepare_spawn),
                ("shell.sudo", cls.prepare_sudo),
                ("shell.external", cls.prepare_external),
                ("shell.invocation_cancel", cls.prepare_invocation_cancel),
                ("shell.invocation_history", cls.prepare_invocation_history),
                ("shell.invocation_observe", cls.prepare_invocation_observe),
                ("shell.session_history", cls.prepare_session_history),
                ("shell.close", cls.prepare_close),
            )
        )

    def ops(self) -> tuple[KernelOperationRegistration, ...]:
        return tuple(
            operation.bind_to(self) for operation in self.operation_declarations()
        )

    # ── Commands ──────────────────────────────────────────────────────────────

    async def prepare_spawn(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = _command_arguments(
            arguments,
            kind=ShellInvocationExecutionKind.PERSISTENT_SESSION,
            session_id=arguments.get("session_id")
            or self._default_session_id(str(ctx.context_id)),
        )
        launch = await self._prepare_session_launch(
            PreparedShellSession(
                connect_id=request.session_id, workdir=request.workdir or None
            ),
            ctx,
            more=(_session_write_requirement(ctx, request.session_id),),
        )

        async def begin(current: StepKernelCtx) -> HandleWork:
            session = await self._join_or_open(
                request.session_id,
                launch,
                current,
                AgentShellLaunchOwner(current.run_id),
            )
            running = await self._start_in_session(
                session, request, current.operation_id, current.network_egress
            )
            return self._handle_work(
                running, lambda: self._finished_in_session(running)
            )

        return PreparedHandleWork(
            provider_input=request,
            begin=begin,
            kept_timeout_seconds=request.timeout,
            requirements=launch.requirements,
            ownership=launch.ownership,
            refusal_aliases=launch.refusal_aliases,
            release=launch.close,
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
        cwd = arguments.get("cwd")
        request = _command_arguments(
            {name: value for name, value in arguments.items() if name != "cwd"},
            kind=kind,
            workdir=str(cwd or ctx.workdir or "."),
        )
        reason = _normalize_justification(
            request.justification, operation=request.operation
        )
        given = _one_shot_input(request)
        # The leaving names this exact command and its standard input in this
        # directory, so a grant of it is not a grant of every command or script
        # run there.
        launch = await self._prepare_launch(
            request.workdir,
            ctx,
            kind,
            lambda principal, path: (
                PermissionRequirement(
                    object=principal.model_copy(
                        update={
                            "argv": request.command,
                            "cwd": path,
                            "input_digest": given.digest,
                        }
                    ),
                    level=PermissionLevel.READ_WRITE,
                ),
            ),
            with_task_environment=kind is ShellInvocationExecutionKind.SUDO,
        )
        path = launch.target.canonical_path
        placed = request.model_copy(update={"workdir": path})

        return PreparedHandleWork(
            provider_input=placed,
            begin=partial(self._start_one_shot, placed, launch),
            kept_timeout_seconds=placed.timeout,
            requirements=launch.requirements,
            ownership=launch.ownership,
            refusal_aliases=launch.refusal_aliases,
            release=launch.close,
            display=CommandAction(
                operation=CommandOperation.SUDO
                if kind is ShellInvocationExecutionKind.SUDO
                else CommandOperation.EXTERNAL,
                argv=request.command,
                cwd=path,
                runs_as=_one_shot_runs_as(),
                justification=reason,
                runs_any_code=command_runs_any_code(request.command),
                script=given.script,
                stdin_secret=given.secret,
            ),
        )

    async def _start_one_shot(
        self,
        request: ShellInvocationArguments,
        launch: _ShellLaunch,
        ctx: StepKernelCtx,
    ) -> HandleWork:
        env, stdin, secrets = _filled_inputs(request)
        sandboxed = request.kind is ShellInvocationExecutionKind.SUDO
        port = (
            self._open_task_shell_process_port
            if sandboxed
            else self._open_external_shell_process_port
        )
        if port is None:
            raise RuntimeError(
                f"{request.operation}: runtime process port is unavailable"
            )
        cwd = Path(request.workdir)
        workdir = cwd if ctx.workdir is None else Path(ctx.workdir)
        operation_id = ctx.operation_id
        process: OneShotShellProcessPort | None = None
        try:
            async with launch.admitted(ctx) as (plan, dotenv):
                process = await port(
                    command=request.command,
                    workdir=workdir,
                    cwd=cwd,
                    context_id=ctx.context_id,
                    run_id=ctx.run_id,
                    process_boundary=ctx.process_boundary,
                    sandbox_profile=plan.profile,
                    filesystem_plan=plan,
                    launch_directory=launch.directory,
                    task_dotenv=dotenv,
                    shared_dir=ctx.shared_dir,
                    network_egress=ctx.network_egress,
                    task_session_controlled_routes=ctx.task_session_controlled_routes,
                    environment=env,
                    operation_id=str(operation_id),
                )
        except BaseException as error:
            if process is not None:
                with CancelScope(shield=True):
                    await process.cancel()
            if not secrets or not isinstance(error, Exception):
                raise
            raise SecretMaskedError(error, secret_mask(secrets)) from None
        started = process

        async def finished() -> tuple[ShellResult, dict[str, object]]:
            try:
                result = await started.result(
                    stdin_text=stdin,
                    timeout=None if request.timeout is None else float(request.timeout),
                    operation_id=str(operation_id),
                )
            except asyncio.CancelledError:
                with CancelScope(shield=True):
                    await started.cancel()
                raise
            # An external command runs as the Host: no Task boundary refused it.
            evidence = (
                self._boundary_evidence(
                    result,
                    process_boundary=ctx.process_boundary,
                    profile=plan.profile,
                    writable_roots=_writable_roots(workdir, plan.profile),
                    cwd=str(cwd),
                )
                if sandboxed
                else {}
            )
            return result, _merge_network_refusals(evidence, started.network_refusals)

        return self._handle_work(
            _RunningCommand(operation_id, request, started.output, secrets), finished
        )

    async def _start_in_session(
        self,
        session: _ShellSession,
        request: ShellInvocationArguments,
        operation_id: OperationId,
        network_egress: NetworkEgressPort | None,
    ) -> _RunningCommand:
        """Queue one command in its session, in the order the calls came."""

        env, stdin, secrets = _filled_inputs(request)
        shell = session.shell
        async with self._sessions_lock:
            if network_egress is not None:
                shell.refresh_network_egress(network_egress)
            shell.begin_network_invocation(str(operation_id))
            try:
                invocation = await shell.spawn_with_env(
                    request.command, request.timeout, env=env or None, stdin_text=stdin
                )
            except BaseException as error:
                shell.close_network_invocation(str(operation_id))
                if not isinstance(error, Exception):
                    raise
                raise SecretMaskedError(error, secret_mask(secrets)) from None
        return _RunningCommand(
            operation_id, request, invocation.output, secrets, (session, invocation)
        )

    async def _finished_in_session(
        self, running: _RunningCommand
    ) -> tuple[ShellResult, dict[str, object]]:
        if running.placed is None:
            raise TypeError("A session command requires its session")
        session, invocation = running.placed
        shell, operation_id = session.shell, str(running.operation_id)
        try:
            await asyncio.wait((invocation.completion,))
        except asyncio.CancelledError:
            with CancelScope(shield=True):
                await shell.cancel_invocation(invocation.invocation_id)
            raise
        finally:
            # A command that ended without a result still stops collecting
            # refusals: an error carries none.
            network = shell.close_network_invocation(operation_id)
        if invocation.completion.cancelled():
            raise _CommandCancelled
        result = invocation.completion.result()
        return result, _merge_network_refusals(
            self._boundary_evidence(
                result,
                process_boundary=session.process_boundary,
                profile=session.sandbox_profile,
                writable_roots=_writable_roots(
                    session.workdir, session.sandbox_profile
                ),
                cwd=shell.get_cwd(),
            ),
            network,
        )

    def _handle_work(
        self,
        running: _RunningCommand,
        finished: Callable[[], Awaitable[tuple[ShellResult, dict[str, object]]]],
    ) -> HandleWork:
        request, operation_id = running.request, running.operation_id
        self._running[operation_id] = running

        async def run() -> HandleWorkResult:
            try:
                return await self._command_result(running, finished)
            finally:
                self._running.pop(operation_id, None)

        return HandleWork(
            handle={
                "invocation_id": handle_token(operation_id),
                "command": list(request.command),
                "session_id": request.session_id,
            },
            run=run,
            stopped=lambda _outcome: _cancelled_command(running),
        )

    async def _command_result(
        self,
        running: _RunningCommand,
        finished: Callable[[], Awaitable[tuple[ShellResult, dict[str, object]]]],
    ) -> HandleWorkResult:
        """One command's result, or the failure it ended with.

        The exit status is the command's own answer, not a failure of the
        invocation. A command the sandbox refused that did not exit 0 is one,
        as every other asynchronous Handle reports a refusal.
        """

        invocation_id = handle_token(running.operation_id)
        try:
            completed, evidence = await finished()
        except _CommandCancelled:
            raise HandleWorkFailed(
                _cancelled_command(running),
                outcome=OperationOutcome.CANCELLED,
                taken_back=True,
            ) from None
        except (subprocess.TimeoutExpired, TimeoutError) as error:
            timeout = running.request.timeout
            raise HandleWorkFailed(
                shell_invocation_timed_out(
                    error,
                    call=_shell_call_label(running.request, running.secrets),
                    invocation_id=invocation_id,
                    timeout_seconds=None if timeout is None else float(timeout),
                    injected_secrets=running.secrets,
                ),
                outcome=OperationOutcome.TIMED_OUT,
            ) from None
        except ShellCommandOutcomeUnknown:
            # The runtime records it, as it does for a start without an answer.
            raise
        except Exception as error:
            raise HandleWorkFailed(_failed_command(running, error)) from None
        recorded = redacted_output(
            completed.output, _injected_secret_replacements(running.secrets)
        )
        result: dict[str, object] = {
            "exit_code": completed.exit_code,
            "stdout": recorded.stdout,
            "stderr": recorded.stderr,
            OUTPUT_ORDER_KEY: committed_order(recorded.order),
            **evidence,
        }
        if completed.stdout_overflowed:
            result["stdout_overflowed"] = True
        denial = shell_boundary_denial(result, invocation_id=invocation_id)
        if denial is not None:
            raise HandleWorkFailed(denial)
        return HandleWorkResult(_JSON_OBJECT_ADAPTER.validate_python(result))

    # ── Sessions ──────────────────────────────────────────────────────────────

    async def prepare_new_session(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        request = PreparedShellSession.model_validate(arguments)
        launch = await self._prepare_session_launch(request, ctx)

        async def execute(
            session: PreparedShellSession, current: StepKernelCtx
        ) -> JsonValue:
            await self._join_or_open(
                session.connect_id,
                launch,
                current,
                AgentShellLaunchOwner(current.run_id),
            )
            return {"session_id": session.connect_id}

        return PreparedEffect(
            provider_input=request,
            _execute=execute,
            requirements=launch.requirements,
            ownership=launch.ownership,
            refusal_aliases=launch.refusal_aliases,
            _close=launch.close,
            needs_its_code=True,
        )

    async def _prepare_session_launch(
        self,
        request: PreparedShellSession,
        ctx: ShellLaunchContext,
        *,
        more: tuple[PermissionRequirement, ...] = (),
    ) -> _ShellLaunch:
        self._reject_released_session(request.connect_id, ctx)
        session = self._grant_session_holder(request.connect_id, ctx)
        workdir = (
            session.workdir
            if session is not None
            else Path(request.workdir or ctx.workdir or ".")
        )
        return await self._prepare_launch(
            str(workdir),
            ctx,
            ShellInvocationExecutionKind.PERSISTENT_SESSION,
            lambda principal, _path: (
                PermissionRequirement(
                    object=principal, level=PermissionLevel.READ_WRITE
                ),
                *more,
            ),
            with_task_environment=session is None,
        )

    async def _prepare_launch(
        self,
        path: str,
        ctx: ShellLaunchContext,
        kind: ShellInvocationExecutionKind,
        environment: Callable[
            [ExecutionEnvironmentPermissionObject, str],
            tuple[PermissionRequirement, ...],
        ],
        *,
        with_task_environment: bool,
    ) -> _ShellLaunch:
        """Hold the directory a shell process starts in and what it asks for."""

        if not Path(path).is_absolute():
            raise ValueError("Shell working directory must be absolute")
        principal = self._execution_environment(kind, ctx)

        def require_principal(current: ShellLaunchContext) -> None:
            # A sudo command follows the sandbox in force when it starts, and
            # on Linux the name of its principal follows with it.
            if (
                kind is not ShellInvocationExecutionKind.SUDO
                and self._execution_environment(kind, current) != principal
            ):
                raise PermissionError("Prepared Shell principal has changed")

        with ExitStack() as held:
            target = await ctx.prepare_file_service_target(
                path, required_access=FileAccess.READ_ONLY
            )
            held.callback(target.close)
            admission = await ctx.admit_filesystem(
                target, required_access=FileAccess.READ_ONLY
            )
            directory = target.retain_directory(admission.observation)
            held.callback(directory.close)
            task_environment = (
                await ctx.prepare_task_environment(
                    workdir=Path(target.canonical_path), shared_dir=ctx.shared_dir
                )
                if with_task_environment
                else None
            )
            held.pop_all()
        cwd = admission.requirement
        asked = environment(principal, target.canonical_path)
        # A shell session is the Context's own; a sudo or external command is not.
        owned = asked if kind is ShellInvocationExecutionKind.PERSISTENT_SESSION else ()
        sources = () if task_environment is None else task_environment.requirements
        aliases = () if task_environment is None else task_environment.refusal_aliases
        return _ShellLaunch(
            target=target,
            directory=directory,
            task_environment=task_environment,
            requirements=(*asked, cwd, *sources),
            ownership=(*ctx.filesystem_ownership, *owned),
            refusal_aliases=tuple(
                dict.fromkeys(((cwd, admission.refusal_aliases), *aliases))
            ),
            require_principal=require_principal,
        )

    async def _join_or_open(
        self,
        session_id: str,
        launch: _ShellLaunch,
        ctx: ShellLaunchContext,
        owner: ShellLaunchOwner,
        *,
        before_open: ShellReleaseFence | None = None,
        initial_operation_id: OperationId | None = None,
    ) -> _ShellSession:
        """The live session of this identity, started if nothing holds it yet.

        The bash process starts here and not at the first command, so its
        lifetime has a Host owner before anything runs in it.
        """

        async with launch.admitted(ctx) as (plan, dotenv), self._sessions_lock:
            self._reject_released_session(session_id, ctx)
            session = self._grant_session_holder(session_id, ctx)
            if session is not None:
                await self._reject_revoked_profile(session, filesystem_plan=plan)
                return session
            if before_open is not None:
                await before_open()
            workdir = Path(launch.target.canonical_path)
            shell = await self._open_shell_session_port(
                workdir=workdir,
                shared_dir=ctx.shared_dir,
                context_id=ctx.context_id,
                owner=owner,
                process_boundary=ctx.process_boundary,
                sandbox_profile=plan.profile,
                filesystem_plan=plan,
                launch_directory=launch.directory,
                task_dotenv=dotenv,
                process_registry=self._process_registry,
                network_egress=ctx.network_egress,
                task_session_controlled_routes=ctx.task_session_controlled_routes,
                initial_operation_id=initial_operation_id,
            )
            session = self._sessions[session_id] = _ShellSession(
                session_id=session_id,
                context_id=str(ctx.context_id),
                workdir=workdir,
                process_boundary=ctx.process_boundary,
                sandbox_profile=plan.profile,
                filesystem_plan=plan,
                shell=shell,
                context_owner=owner
                if not isinstance(owner, AgentShellLaunchOwner)
                else None,
            )
            return session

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
        """Run one App command in a session of its own, which ends with it."""

        request = ShellInvocationArguments(**dict(call), session_id=identity.session_id)
        _require_runnable(request)
        if identity.command != call.command:
            raise PermissionError("Spawn arguments differ from the recorded invocation")
        resolved: ResolvedSecretArguments | None = None

        async def before_open() -> None:
            nonlocal resolved
            resolved = await authorize_open()

        launch = await self._prepare_session_launch(
            PreparedShellSession(connect_id=identity.session_id),
            ctx,
            more=(_session_write_requirement(ctx, identity.session_id),),
        )
        session: _ShellSession | None = None
        completion: HandleCompletion | None = None
        try:
            session = await self._join_or_open(
                identity.session_id,
                launch,
                ctx,
                owner,
                before_open=before_open,
                initial_operation_id=operation_id,
            )
            if stdout_limit is not None:
                if not isinstance(session.shell, BoundedShellCapture):
                    raise OperationRefused(
                        "This shell cannot bound App command output."
                    )
                session.shell.bound_output(stdout_limit)
            with bound_secret_arguments(resolved):
                running = await self._start_in_session(
                    session, request, operation_id, ctx.network_egress
                )
            try:
                ended = await self._command_result(
                    running, lambda: self._finished_in_session(running)
                )
            except HandleWorkFailed as failure:
                completion = HandleCompletionWithError(
                    operation_id=operation_id,
                    identity=identity,
                    operation="shell.invocation",
                    status=failure.outcome,
                    error=failure.error,
                )
            else:
                completion = HandleCompletionWithResult(
                    operation_id=operation_id,
                    identity=identity,
                    operation="shell.invocation",
                    result=SyscallResult(value=ended.value),
                )
        finally:
            launch.close()
            try:
                with CancelScope(shield=True):
                    await self._close_shell_session(identity.session_id)
            except Exception as error:
                if completion is None:
                    raise ShellReceiverReleaseUncertain(
                        "The Shell receiver did not confirm exit"
                    ) from error
                logger.opt(exception=error).warning(
                    "Shell receiver release failed after completion; operation_id={}",
                    operation_id,
                )
        invocation = None if running.placed is None else running.placed[1]
        return SubscriptionShellOutcome(
            completion=completion,
            execution=invocation.execution_interval()
            if isinstance(invocation, ObservedShellInvocation)
            else None,
        )

    async def _close_shell_session(self, session_id: str) -> None:
        async with self._sessions_lock:
            session = self._sessions.get(session_id)
            if session is not None:
                await self._end_session(session)

    async def _end_session(self, session: _ShellSession) -> None:
        """Stop one session for good; the caller holds ``_sessions_lock``."""

        if session.context_owner is None:
            self._released_sessions.setdefault(session.session_id, session.context_id)
        await session.shell.stop()
        self._sessions.pop(session.session_id, None)

    async def _reject_revoked_profile(
        self,
        session: _ShellSession,
        *,
        filesystem_plan: ExecutionFilesystemPlan,
    ) -> None:
        """Spend a session identity whose filesystem profile no longer applies.

        Committed File permission facts change the effective profile carried by
        the next request. Comparing it here is what makes a revoked workspace
        unreachable without any component watching a revision.
        """

        profile = filesystem_plan.profile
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
        await self._end_session(session)
        raise RuntimeError(
            "[ShellDriver] session filesystem profile was revoked: "
            f"session_id={session.session_id!r}, context_id={session.context_id!r}, "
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

    # ── Calls on what is open or was run ──────────────────────────────────────

    def _holder(
        self, ctx: StepKernelCtx, operation: str, holds: "Callable[[ShellDriver], bool]"
    ) -> "ShellDriver":
        """The driver of this Context that holds the session or the command.

        A CodeRun's call reads the Context's current configuration, so what an
        earlier call opened may belong to the driver of a view built before
        that configuration changed.
        """

        operations = require_run_owned_operations(ctx)
        if holds(self) or not isinstance(operations, ContextExecutionRegistrarSource):
            return self
        return next(
            (
                registrar
                for registrar in operations.acquired_execution_registrars(operation)
                if isinstance(registrar, ShellDriver) and holds(registrar)
            ),
            self,
        )

    @staticmethod
    def _prepared_call[Call: BaseModel](
        call: Call,
        ctx: StepKernelCtx,
        execute: Callable[[Call, StepKernelCtx], Awaitable[JsonValue]],
        *,
        resource_kind: str,
        resource_identity: str,
        level: PermissionLevel,
    ) -> PreparedEffectPort:
        # What the driver's table and the recorded rows hold proves ownership;
        # an explicit NONE is still judged by the one check of the call.
        requirement = PermissionRequirement(
            object=RuntimeResourcePermissionObject(
                instance_id=ctx.instance_id,
                context_id=ctx.context_id,
                resource_kind=resource_kind,
                resource_identity=resource_identity,
            ),
            level=level,
        )
        return PreparedEffect(
            provider_input=call,
            _execute=execute,
            requirements=(requirement,),
            ownership=(requirement,),
        )

    def _prepared_command_call(
        self,
        arguments: JsonObject,
        ctx: StepKernelCtx,
        operation: str,
        execute: "Callable[[ShellDriver, ShellInvocationCall, StepKernelCtx], Awaitable[JsonValue]]",
        level: PermissionLevel = PermissionLevel.READ,
    ) -> PreparedEffectPort:
        call = _call_of_a_handle(ShellInvocationCall, arguments)
        _command_record(ctx, call.operation_id)
        holder = self._holder(
            ctx, operation, lambda driver: call.operation_id in driver._running
        )
        return self._prepared_call(
            call,
            ctx,
            partial(execute, holder),
            resource_kind="shell_invocation",
            resource_identity=str(call.operation_id),
            level=level,
        )

    async def prepare_invocation_cancel(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return self._prepared_command_call(
            arguments,
            ctx,
            "shell.invocation_cancel",
            ShellDriver._cancel_invocation,
            PermissionLevel.READ_WRITE,
        )

    async def prepare_invocation_history(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return self._prepared_command_call(
            arguments,
            ctx,
            "shell.invocation_history",
            ShellDriver._invocation_history,
        )

    async def prepare_invocation_observe(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        return self._prepared_command_call(
            arguments,
            ctx,
            "shell.invocation_observe",
            ShellDriver._observe_invocation,
        )

    async def prepare_session_history(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        call = _call_of_a_handle(ShellSessionCall, arguments)
        holder = self._session_holder(call.session_id, ctx, "shell.session_history")
        if not holder.shell_session_is_owned(
            context_id=ctx.context_id, session_id=call.session_id
        ) and not any(_session_records(ctx, call.session_id)):
            raise PermissionError(
                "Shell session has no owning live or canonical record"
            )
        return self._prepared_call(
            call,
            ctx,
            self._session_history,
            resource_kind="shell_session",
            resource_identity=call.session_id,
            level=PermissionLevel.READ,
        )

    async def prepare_close(
        self, arguments: JsonObject, ctx: StepKernelCtx
    ) -> PreparedEffectPort:
        call = _call_of_a_handle(ShellSessionCall, arguments)
        holder = self._session_holder(call.session_id, ctx, "shell.close")
        if not holder.shell_session_is_owned(
            context_id=ctx.context_id, session_id=call.session_id
        ):
            raise PermissionError(
                "Shell session has no owning live or canonical record"
            )
        return self._prepared_call(
            call,
            ctx,
            holder._close_session,
            resource_kind="shell_session",
            resource_identity=call.session_id,
            level=PermissionLevel.READ_WRITE,
        )

    def _session_holder(
        self, session_id: str, ctx: StepKernelCtx, operation: str
    ) -> "ShellDriver":
        holder = self._holder(
            ctx,
            operation,
            lambda driver: driver.shell_session_is_owned(
                context_id=ctx.context_id, session_id=session_id
            ),
        )
        holder._require_not_closed(session_id, ctx)
        return holder

    async def _observe_invocation(
        self, call: ShellInvocationCall, ctx: StepKernelCtx
    ) -> JsonValue:
        """Where a command is and the end of what it wrote; consumes nothing."""

        record = _command_record(ctx, call.operation_id)
        running = self._running.get(call.operation_id)
        if record.phase is OperationPhase.SETTLED:
            retained = (
                record.result.value
                if record.result is not None
                else None
                if record.error is None
                else record.error.details
            )
            output = retained if isinstance(retained, dict) else {}
            exit_code = output.get("exit_code")
            # The recorded outcome is the one authority: the same mapping the
            # [Handles] row and await use states this snapshot.
            snapshot: dict[str, object] = {
                "status": result_state_for_operation_outcome(record.outcome).value,
                "outcome": None if record.outcome is None else record.outcome.value,
                "exit_code": exit_code if isinstance(exit_code, int) else None,
                **_tails(
                    str(output.get("stdout") or ""), str(output.get("stderr") or "")
                ),
                "note": "invocation is no longer live; await the Handle for its recorded outcome",
            }
            return _JSON_OBJECT_ADAPTER.validate_python(snapshot)
        self._require_open_session_of(record, ctx)
        output_so_far = (
            ShellOutput(stdout="", stderr="") if running is None else running.output()
        )
        running_as = None if running is None else running.running_as
        return _JSON_OBJECT_ADAPTER.validate_python(
            {
                "status": ResultState.PENDING.value,
                **({} if running_as is None else {"running_as": running_as.value}),
                **_tails(output_so_far.stdout, output_so_far.stderr),
                # Only the recorded outcome states how a command ended.
                "note": (
                    "the command has ended and its outcome is being recorded; "
                    "await invocation reads it"
                )
                if running_as is None
                else _RUNNING_NOTES[running_as],
            }
        )

    def _require_open_session_of(
        self, record: OperationRecord, ctx: StepKernelCtx
    ) -> None:
        """Refuse to read a pending command whose session was closed."""

        arguments = record.request.arguments
        session_id = arguments.get("session_id") if isinstance(arguments, dict) else ""
        if session_id:
            self._require_not_closed(str(session_id), ctx)

    async def _cancel_invocation(
        self, call: ShellInvocationCall, ctx: StepKernelCtx
    ) -> JsonValue:
        """End one command, and nothing else its session holds.

        The session ends its own command first, because only it knows whether
        the command can be ended alone: it is taken out of the queue or its
        process group is killed, and one that runs in the session's own bash is
        refused. The runtime then records the end.
        """

        running = self._running.get(call.operation_id)
        cancelled = False
        if running is not None:
            ended = ShellCancelOutcome.CANCELLED
            if running.placed is not None:
                session, invocation = running.placed
                ended = await session.shell.cancel_invocation(invocation.invocation_id)
            if ended is ShellCancelOutcome.RUNS_IN_SESSION_SHELL:
                raise ShellInvocationRunsInSessionShell(
                    "shell.invocation_cancel: the invocation runs in the session's "
                    f"own bash; operation_id={call.operation_id!r}"
                )
            if ended is ShellCancelOutcome.CANCELLED:
                operations = require_run_owned_operations(ctx)
                if not isinstance(operations, HandleWorkCancellation):
                    raise TypeError("This Host cannot end the work of a Handle")
                recorded = await operations.cancel_handle_work(call.operation_id)
                cancelled = recorded or running.placed is not None
        return {"cancelled": cancelled, "invocation_id": call.invocation_id}

    async def _session_history(
        self, call: ShellSessionCall, ctx: StepKernelCtx
    ) -> JsonValue:
        summaries: list[ShellSessionInvocationSummary] = []
        for record, arguments in _session_records(ctx, call.session_id):
            result = record.result.value if record.result is not None else None
            exit_code = result.get("exit_code") if isinstance(result, dict) else None
            command = arguments.get("command")
            summaries.append(
                ShellSessionInvocationSummary(
                    invocation_id=handle_token(record.operation_id),
                    command=tuple(str(part) for part in command)
                    if isinstance(command, list)
                    else (),
                    status=operation_status_label(record),
                    exit_code=exit_code if isinstance(exit_code, int) else None,
                )
            )
        return _JSON_OBJECT_ADAPTER.validate_python(
            _history_payload(summaries, limit=call.limit)
        )

    async def _invocation_history(
        self, call: ShellInvocationCall, ctx: StepKernelCtx
    ) -> JsonValue:
        record = _command_record(ctx, call.operation_id)
        output: ShellOutput | None = None
        if record.result is not None:
            result = record.result.value
            if not isinstance(result, dict):
                raise RuntimeError(
                    "shell.invocation_history: the recorded result is not an object; "
                    f"operation_id={call.operation_id!r}"
                )
            order = recorded_order(result.get(OUTPUT_ORDER_KEY))
            if order is None:
                raise ShellOutputOrderNotRecorded(
                    "shell.invocation_history: the committed result holds no "
                    f"output order; operation_id={call.operation_id!r}"
                )
            output = ShellOutput(
                stdout=str(result.get("stdout") or ""),
                stderr=str(result.get("stderr") or ""),
                order=order,
            )
        elif record.phase is not OperationPhase.SETTLED:
            self._require_open_session_of(record, ctx)
            running = self._running.get(call.operation_id)
            output = None if running is None else running.output()
        return _JSON_OBJECT_ADAPTER.validate_python(
            _history_payload(
                [] if output is None else _all_output_records(output), limit=call.limit
            )
        )

    async def _close_session(
        self, call: ShellSessionCall, ctx: StepKernelCtx
    ) -> JsonValue:
        self._require_held_session(call.session_id, ctx)
        await self._close_shell_session(call.session_id)
        return {"ok": True, "closed": True, "session_id": call.session_id}

    async def open_context(self, context_id: ContextId) -> None:
        """A Context opens no shell until a command asks for one."""

    async def release_context(self, context_id: ContextId) -> None:
        for session_id, session in tuple(self._sessions.items()):
            if session.context_id == str(context_id):
                await self._close_shell_session(session_id)

    async def shutdown(self) -> None:
        for session_id in tuple(self._sessions):
            await self._close_shell_session(session_id)


def _command_arguments(
    arguments: JsonObject, *, kind: ShellInvocationExecutionKind, **placed: object
) -> ShellInvocationArguments:
    """The one validated form of a spawn, sudo or external call."""

    call = bind_shell_spawn(arguments)
    request = validate_tool_arguments(
        ShellInvocationArguments,
        {**arguments, **dict(call), "kind": kind, **placed},
        hints={"command": SHELL_SPAWN_COMMAND_HINT},
    )
    _require_runnable(request)
    return request


def _require_runnable(request: ShellInvocationArguments) -> None:
    command = request.command
    if request.kind is ShellInvocationExecutionKind.PERSISTENT_SESSION and any(
        command[index : index + 3]
        in (("uv", "pip", "install"), ("uv", "pip", "uninstall"))
        for index in range(len(command) - 2)
    ):
        raise ShellCommandBlocked(
            "Use me.packages to install or remove Python distributions "
            "in this Task environment"
        )
    reject_secret_placeholders(command, sink="shell.command")
    require_caller_environment_names(
        dict.fromkeys(dict(request.env), ""), source="shell invocation environment"
    )


def _cancelled_command(running: _RunningCommand) -> SyscallError:
    invocation_id = handle_token(running.operation_id)
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("shell_invocation_cancelled"),
        developer=DeveloperDiagnostic(
            summary=f"Shell invocation {invocation_id!r} was cancelled"
        ),
        agent_sentence=call_outcome_sentence(
            _shell_call_label(running.request, running.secrets),
            CallOutcome.CANCELLED,
            "it had been started and may have taken effect",
        ),
        details={"invocation_id": invocation_id},
    )


def _failed_command(running: _RunningCommand, error: Exception) -> SyscallError:
    message = upstream_error_text(
        body=None,
        text=str(error),
        error_type=type(error).__name__,
        credentials=secret_mask(running.secrets).forms,
    ).message
    invocation_id = handle_token(running.operation_id)
    return SyscallError(
        category=SyscallErrorCategory.EXTERNAL,
        code=SyscallErrorCode("shell_invocation_failed"),
        developer=DeveloperDiagnostic(
            summary=f"Shell invocation {invocation_id!r} failed: {message}"
        ),
        agent_sentence=call_failure_sentence(
            _shell_call_label(running.request, running.secrets), message
        ),
        details={"exception_type": type(error).__name__},
    )
