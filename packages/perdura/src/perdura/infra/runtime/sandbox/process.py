"""SandboxProcess — manages the isolated Python subprocess via ZMQ IPC.

One instance per AgentPCB (created on __enter__, stopped on __exit__).

exec_step() submits one code block to the subprocess and returns when the
subprocess sends back an exec_result message.  While the subprocess is
executing, any syscall_request messages from it are routed through the
on_syscall callback (supplied by _Runner._run_step).
"""

import asyncio
import contextvars
import hashlib
import math
import selectors
import socket
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import partial
from itertools import count as _count
from pathlib import Path
from typing import (
    Any,  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    TypedDict,
)

import anyio
from anyio import to_thread
from loguru import logger
from opentelemetry.trace import StatusCode
from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.filesystem_identity import (
    FilesystemIdentity,
    FilesystemNamespace,
)
from perdura.abi.execution.network import (
    TaskEgressUpstreamProxy,
    TaskSessionControlledEgressRoute,
    TaskSessionNetworkRoutes,
)
from perdura.abi.execution.process_boundary import (
    LandlockApplicationOutcome,
    ProcessBoundaryKind,
    ResolvedProcessBoundary,
    SandboxMode,
)
from perdura.abi.execution.process_environment import (
    SANDBOX_TEMPORARY_DIRECTORY,
    HostExecutionSnapshot,
)
from perdura.abi.execution.python_value import (
    HandleResultRef,
    PythonResultRef,
    PythonValueRef,
    PythonValueTransfer,
)
from perdura.abi.execution.sandbox import (
    IZmqHub,
    OnSyscallCallback,
    SandboxProfile,
    SandboxStartProfile,
    SyscallHandlerStepAbort,
)
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
    SubmissionToken,
)
from perdura.abi.execution.syscall import (
    OperationResult,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.notice.agent_context import AgentDataPlaneNamespaceObservation
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
from perdura.abi.plugin.permission import (
    FilesystemObjectExtent,
    FilesystemPermissionObject,
    PermissionLevel,
    PermissionRequirement,
)
from perdura.abi.plugin.provider import ProviderSandboxEnvMutator
from perdura.abi.plugin.provider_stream_liveness import (
    provider_stop_bound,
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.abi.plugin.sandbox_bindings import (
    BuiltinModuleSpec,
    CallableBindingSpec,
    ToolClassSpec,
    parse_builtin_module_specs,
    parse_callable_binding_spec,
    parse_tool_class_specs,
)
from perdura.abi.tool.documentation_snapshot import (
    ToolDocsSnapshot,
    parse_tool_docs_snapshot,
)
from perdura.abi.tool.results import CheckResult
from perdura.infra.persistence.context.layout import (
    sandbox_boot_path,
    sandbox_patch_config_path,
    sandbox_profile_path,
    step_output_root,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ProcessRegistry,
)
from perdura.infra.process.process_liveness import process_identity_still_alive
from perdura.infra.runtime.execution.python_runtime_source import PythonRuntimeSource
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
)
from perdura.infra.runtime.sandbox.blob_store import (
    BlobPurpose,
    SharedBlobStore,
    create_shared_blob_journal,
)
from perdura.infra.runtime.sandbox.bootstrap_view import (
    BootstrapViewObservation,
    LinuxNamespaceView,
    acknowledge_bootstrap_view,
    bootstrap_view_channel,
    receive_bootstrap_view,
)
from perdura.infra.runtime.sandbox.code_run_protocol import (
    CODE_RUN_CANCEL,
    CODE_RUN_START,
    CodeRunExit,
    CodeRunFileLimit,
    SandboxCodeRunResult,
    read_code_run_positions,
)
from perdura.infra.runtime.sandbox.filesystem_bind_plan import (
    NativeFilesystemBinding,
    NativeFilesystemDenialMask,
    PlannedFilesystemBinding,
)
from perdura.infra.runtime.sandbox.filesystem_launch_lease import (
    NativeFilesystemLaunchLease,
)
from perdura.infra.runtime.sandbox.held_filesystem_view import (
    FilesystemBindIntent,
    HeldDirectoryAnchor,
    HeldFileAnchor,
    HeldFilesystemView,
    NativeExecutionContextBuilder,
    NativeFilesystemViews,
    pin_constructor_private_tmp,
    walk_anchored,
)
from perdura.infra.runtime.sandbox.isolated_bootstrap import (
    RUNTIME_UNIMPORTABLE_EXIT_CODE,
)
from perdura.infra.runtime.sandbox.network_egress import (
    TaskEgressAuthority,
    TaskSessionEgressRouter,
)
from perdura.infra.runtime.sandbox.network_egress_transport import UnixEgressServer
from perdura.infra.runtime.sandbox.patches import (
    CPU_CEILING_TERMINATION_RETURNCODES,
    SandboxComputeCeilings,
    resolve_compute_ceilings,
)
from perdura.infra.runtime.sandbox.process_contract import (
    SandboxFailedOutcome,
    SandboxStepOutcome,
)
from perdura.infra.runtime.sandbox.process_env import (
    build_patch_config,
    build_sandbox_env,
    file_boundary_config,
    without_launch_environment,
    write_patch_config_file,
)
from perdura.infra.runtime.sandbox.process_home import (
    ProcessHomeLease,
    ProcessHomeRegistry,
    ProcessHomeUnavailable,
)
from perdura.infra.runtime.sandbox.process_ipc import (
    SandboxBoundaryFailure,
    dispatch_message,
    exit_watcher,
    handle_syscall,
    send,
    stderr_logger,
)
from perdura.infra.runtime.sandbox.process_launch import (
    build_subprocess_cmd,
    find_venv_python,
    isolated_bootstrap_script,
)
from perdura.infra.runtime.sandbox.spare_sandbox import (
    BoundSpare,
    SpareLaunch,
    SpareSandboxProcesses,
    seatbelt_confines,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential
from perdura.infra.runtime.sandbox.task_namespace_launch import (
    prepare_ordinary_peer_ipc,
)
from perdura.infra.runtime.sandbox.zmq_hub import ZMQPeerUnreachable
from perdura.infra.telemetry.otel import get_tracer, inject_trace_context
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.code_run_state import CodeRunId, CodeRunStopPoint
from perdura.kernel.context.filesystem_sources import FilesystemSourceRegistry
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.models import StepError
from perdura.kernel.execution.namespace_generation import (
    HandleStateAssignment,
    HeldNamespaceBuffer,
    NamespaceGraphBuffer,
    NamespacePayloadChecksum,
    dump_namespace,
)
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
    StepRuntimePreparation,
)
from perdura.kernel.execution.namespace_transport import (
    decode_generation,
    encode_generation,
)
from perdura.kernel.execution.python_value import (
    PythonValueGraph,
    PythonValueRepository,
    ReturnedHandleTransfer,
)
from perdura.kernel.execution.sandbox_errors import (
    SandboxComputeCeilingExceeded,
    SandboxCrashError,
    SandboxExecDeadlineExceeded,
    TaskEnvironmentUnavailable,
)
from perdura.kernel.operation.deadline import LocalDeadline, create_local_deadline
from perdura.kernel.run.failure import RunFailure
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import (
    ContextId,
    OccurredAt,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from pydantic import BaseModel, ConfigDict, TypeAdapter
from returns.result import Failure, Result, Success
from transitions import Machine, MachineError

# Type-boundary rationale: CONNECTED and sandbox_ready carry the existing
# bootstrap IPC payload, whose schema is owned by the sandbox subprocess protocol.
type _SandboxBootPayload = dict[str, Any]


_OPERATION_RESULT_ADAPTER = TypeAdapter(OperationResult)
_PYTHON_RESULT_REF_ADAPTER = TypeAdapter(PythonResultRef)


def _validate_namespace_observation(
    value: object,
) -> AgentDataPlaneNamespaceObservation:
    if not isinstance(value, dict):
        raise TypeError(
            "SandboxProcess namespace observation must be an IPC object; "
            f"actual_type={type(value).__name__!r}"
        )
    normalized: dict[str, object] = {}
    for field_name in ("functions", "handles", "variables"):
        rows = value.get(field_name)
        if not isinstance(rows, list):
            raise TypeError(
                "SandboxProcess namespace observation field must be an IPC array; "
                f"field={field_name!r} actual_type={type(rows).__name__!r}"
            )
        normalized[field_name] = tuple(rows)
    variable_memory_total_bytes = value.get("variable_memory_total_bytes")
    if (
        not isinstance(variable_memory_total_bytes, int)
        or isinstance(variable_memory_total_bytes, bool)
        or variable_memory_total_bytes < 0
    ):
        raise TypeError(
            "SandboxProcess namespace observation memory total must be a "
            "non-negative integer; "
            f"actual={variable_memory_total_bytes!r}"
        )
    normalized["variable_memory_total_bytes"] = variable_memory_total_bytes
    # The sandbox is the only side that observes a subscript read; a Step's
    # readers are answered from this field.
    read_public_paths = value.get("read_public_paths", [])
    if not isinstance(read_public_paths, list):
        raise TypeError(
            "SandboxProcess namespace observation read paths must be an IPC "
            f"array; actual_type={type(read_public_paths).__name__!r}"
        )
    normalized["read_public_paths"] = tuple(read_public_paths)
    # The sandbox stamps which public names are containers of Handles only;
    # without it the prompt renders their elements one by one.
    flat_containers = value.get("flat_handle_container_public_paths", [])
    if not isinstance(flat_containers, list):
        raise TypeError(
            "SandboxProcess namespace observation flat Handle containers must "
            f"be an IPC array; actual_type={type(flat_containers).__name__!r}"
        )
    normalized["flat_handle_container_public_paths"] = frozenset(flat_containers)
    return AgentDataPlaneNamespaceObservation.model_validate(normalized)


_SANDBOX_BOOT_SCHEMA_VERSION = 4
_SANDBOX_CLEANUP_DEADLINE_S = 5.0


def _ceiling_key(field_name: str) -> str:
    """Name a ceiling in a failure the same way its configuration names it."""
    if field_name not in SandboxComputeCeilings.model_fields:
        raise ValueError(
            "process._ceiling_key: SandboxComputeCeilings declares no such "
            f"ceiling; field_name={field_name!r} "
            f"declared={sorted(SandboxComputeCeilings.model_fields)!r}"
        )
    return field_name


_ADDRESS_SPACE_CEILING_KEY = _ceiling_key("rlimit_as_mb")
_CPU_CEILING_KEY = _ceiling_key("rlimit_cpu_seconds")


def _names_memory_error(summary: str) -> bool:
    headline = f"{MemoryError.__name__}:"
    return any(line.startswith(headline) for line in summary.splitlines())


def _cpu_ceiling_crash_reason(
    *,
    returncode: int | None,
    ceilings: SandboxComputeCeilings,
    task_id: str,
    submission_token: SubmissionToken,
    step_timeout: float,
) -> str | None:
    """Name the CPU ceiling when the OS terminated the sandbox process on it."""
    if ceilings.rlimit_cpu_seconds == 0:
        return None
    if returncode is None:
        return None
    if returncode not in CPU_CEILING_TERMINATION_RETURNCODES:
        return None
    return (
        "SandboxProcess.exec_step: the sandbox process exhausted its configured "
        f"CPU ceiling; ceiling={_CPU_CEILING_KEY} "
        f"configured_value={ceilings.rlimit_cpu_seconds} unit=seconds "
        f"observed=SIGXCPU returncode={returncode} "
        f"step_timeout_seconds={step_timeout} "
        f"task_id={task_id!r} submission_token={str(submission_token)!r}"
    )


def _release_response_future[T](future: asyncio.Future[T]) -> None:
    """Finish the dispatch caller's ownership without replacing its outcome."""
    if not future.done():
        future.cancel()
    if not future.cancelled():
        future.exception()


def _attribute_address_space_ceiling(
    outcome: SandboxStepOutcome,
    *,
    ceilings: SandboxComputeCeilings,
    task_id: str,
    submission_token: SubmissionToken,
) -> SandboxStepOutcome:
    """Name the address-space ceiling on a Step whose allocation exceeded it."""
    if ceilings.rlimit_as_mb == 0:
        return outcome
    if not isinstance(outcome, SandboxFailedOutcome):
        return outcome
    if not _names_memory_error(outcome.step_error.developer.summary):
        return outcome
    attribution = (
        "SandboxProcess.exec_step: the Step allocation exceeded the configured "
        f"address-space ceiling; ceiling={_ADDRESS_SPACE_CEILING_KEY} "
        f"configured_value={ceilings.rlimit_as_mb} unit=MiB "
        f"task_id={task_id!r} submission_token={str(submission_token)!r}"
    )
    ceiling = f"The Step exceeded its memory ceiling of {ceilings.rlimit_as_mb} MiB."

    def attributed(error: StepError | RunFailure) -> dict[str, object]:
        return {
            "developer": DeveloperDiagnostic(
                summary=f"{error.developer.summary}\n{attribution}"
            ),
            "agent_sentence": f"{error.agent_sentence}\n{ceiling}",
        }

    return outcome.model_copy(
        update={
            "step_error": outcome.step_error.model_copy(
                update=attributed(outcome.step_error)
            ),
            "run_error": outcome.run_error.model_copy(
                update=attributed(outcome.run_error)
            ),
        }
    )


def _log_exec_result(
    submission_token: SubmissionToken, outcome: SandboxStepOutcome
) -> None:
    """State one exec result; a failed one with the cause the Agent is shown."""

    if not isinstance(outcome, SandboxFailedOutcome):
        logger.debug(
            "[sandbox.exec_block] submission_token={} result={}",
            submission_token,
            type(outcome).__name__,
        )
        return
    error = outcome.step_error
    logger.bind(
        sandbox_failure={
            "category": error.category.value,
            "location": error.location,
            "summary": error.developer.summary,
            "agent_sentence": error.agent_sentence,
        }
    ).debug(
        "[sandbox.exec_block] submission_token={} result={} category={} "
        "location={} summary={!r} agent_sentence={!r}",
        submission_token,
        type(outcome).__name__,
        error.category.value,
        error.location,
        error.developer.summary,
        error.agent_sentence,
    )


# How long the subprocess gets to die and be reaped once it has been signalled.
SANDBOX_SUBPROCESS_REAP_BUDGET_SECONDS = 5.0

# How long closing a sandbox may take in total. It has to exceed the reap budget
# above, which is the one step of a close that must always complete; the rest is
# releasing what the close itself already cancelled.
SANDBOX_CLOSE_BUDGET_SECONDS = 10.0


def _remaining_boot_timeout(boot_deadline: float | None) -> float | None:
    if boot_deadline is None:
        return None
    return max(0.0, boot_deadline - time.monotonic())


_HOST_STOP_BOOT_REASON = (
    "sandbox boot cancelled because the host stop is already marked"
)


class _UnfinishedBootOwnership:
    """Which side owns an in-flight boot: the boot, or the host stop.

    Both decisions are synchronous. There is no lock to hold across the spawn,
    and a stop that arrives after the boot has claimed completion does not
    take the process. Completion reads the bound stop itself: the watcher's
    flag is still clear when that stop was marked in the same turn.
    """

    def __init__(self) -> None:
        self._finished = False
        self._stopped = False

    @property
    def finished(self) -> bool:
        return self._finished

    def stop_owns_unfinished(self) -> bool:
        if self._finished:
            return False
        self._stopped = True
        return True

    def claim_completion(self) -> bool:
        # ``_stopped`` is only the watcher's bookkeeping. READY and the mark
        # can land in one turn, before that task runs.
        if self._stopped or provider_stop_marked():
            return False
        self._finished = True
        return True


class SandboxProcessState(StrEnum):
    NEW = "new"
    HUB_REGISTERED = "hub_registered"
    SPAWNED = "spawned"
    AWAITING_CONNECTION = "awaiting_connection"
    CONNECTED = "connected"
    FAILED = "failed"
    CLOSING = "closing"
    CLOSED = "closed"


class SandboxBootErrorCode(StrEnum):
    RENDER_FAILED = "sandbox_render_failed"
    SPAWN_FAILED = "sandbox_spawn_failed"
    EXITED_BEFORE_CONNECTION = "sandbox_exited_before_connection"
    CONNECTION_TIMED_OUT = "sandbox_connection_timed_out"
    READY_TIMED_OUT = "sandbox_ready_timed_out"
    EXITED_BEFORE_READY = "sandbox_exited_before_ready"
    BOOT_CANCELLED = "sandbox_boot_cancelled"
    CLEANUP_FAILED = "sandbox_cleanup_failed"


class SandboxSpawnStatus(StrEnum):
    NOT_STARTED = "not_started"
    SPAWNED = "spawned"
    FAILED = "failed"


class SandboxHandshakeStatus(StrEnum):
    NOT_STARTED = "not_started"
    AWAITING_CONNECTION = "awaiting_connection"
    CONNECTED = "connected"
    TIMED_OUT = "timed_out"
    EXITED_BEFORE_CONNECTION = "exited_before_connection"
    EXITED_BEFORE_READY = "exited_before_ready"
    CANCELLED = "cancelled"
    FAILED = "failed"


class SandboxCleanupStatus(StrEnum):
    NOT_STARTED = "not_started"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class SandboxBootDurations(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    spawn: float = 0.0
    connection_wait: float = 0.0
    ready_wait: float = 0.0


class SandboxBootError(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    code: SandboxBootErrorCode
    location: str
    reason: str
    task_id: str
    backend: str
    lifecycle_state: SandboxProcessState
    expected_condition: str
    observed_condition: str
    connection_deadline_seconds: float
    cleanup_deadline_seconds: float
    bounded_stderr: str | None = None
    child_returncode: int | None = None
    cleanup_failure: str | None = None


class SandboxBootState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int
    task_id: str
    backend: str
    semantic_guarantees: tuple[str, ...]
    # The real, per-process outcome this Task's own sandbox process reported
    # over the boot handshake -- UNKNOWN until a ready payload is actually
    # received (see LandlockApplicationOutcome). Never inferred from
    # `semantic_guarantees` alone, which states only what the Host's
    # capability probe found possible.
    landlock_outcome: LandlockApplicationOutcome = LandlockApplicationOutcome.UNKNOWN
    lifecycle_state: SandboxProcessState
    spawn_status: SandboxSpawnStatus
    handshake_status: SandboxHandshakeStatus
    connection_deadline_seconds: float
    cleanup_status: SandboxCleanupStatus
    cleanup_deadline_seconds: float
    bounded_durations_ms: SandboxBootDurations
    compute_ceilings: SandboxComputeCeilings
    boot_error: SandboxBootError | None = None


class _SandboxTransition(TypedDict):
    event: str
    source: SandboxProcessState
    dest: SandboxProcessState


class SandboxProcessLifecycle:
    """Finite-state authority for one sandbox subprocess boot lifetime."""

    _TRANSITIONS: tuple[_SandboxTransition, ...] = (
        {
            "event": "register_hub",
            "source": SandboxProcessState.NEW,
            "dest": SandboxProcessState.HUB_REGISTERED,
        },
        {
            "event": "spawn_child",
            "source": SandboxProcessState.HUB_REGISTERED,
            "dest": SandboxProcessState.SPAWNED,
        },
        {
            "event": "await_connected",
            "source": SandboxProcessState.SPAWNED,
            "dest": SandboxProcessState.AWAITING_CONNECTION,
        },
        {
            "event": "receive_connected",
            "source": SandboxProcessState.AWAITING_CONNECTION,
            "dest": SandboxProcessState.CONNECTED,
        },
        {
            "event": "fail",
            "source": SandboxProcessState.HUB_REGISTERED,
            "dest": SandboxProcessState.FAILED,
        },
        {
            "event": "fail",
            "source": SandboxProcessState.SPAWNED,
            "dest": SandboxProcessState.FAILED,
        },
        {
            "event": "fail",
            "source": SandboxProcessState.AWAITING_CONNECTION,
            "dest": SandboxProcessState.FAILED,
        },
        {
            "event": "fail",
            "source": SandboxProcessState.CONNECTED,
            "dest": SandboxProcessState.FAILED,
        },
        {
            "event": "fail",
            "source": SandboxProcessState.CLOSING,
            "dest": SandboxProcessState.FAILED,
        },
        {
            "event": "close",
            "source": SandboxProcessState.NEW,
            "dest": SandboxProcessState.CLOSED,
        },
        {
            "event": "close",
            "source": SandboxProcessState.HUB_REGISTERED,
            "dest": SandboxProcessState.CLOSING,
        },
        {
            "event": "close",
            "source": SandboxProcessState.SPAWNED,
            "dest": SandboxProcessState.CLOSING,
        },
        {
            "event": "close",
            "source": SandboxProcessState.AWAITING_CONNECTION,
            "dest": SandboxProcessState.CLOSING,
        },
        {
            "event": "close",
            "source": SandboxProcessState.CONNECTED,
            "dest": SandboxProcessState.CLOSING,
        },
        {
            "event": "close",
            "source": SandboxProcessState.FAILED,
            "dest": SandboxProcessState.CLOSING,
        },
        {
            "event": "cleanup_complete",
            "source": SandboxProcessState.CLOSING,
            "dest": SandboxProcessState.CLOSED,
        },
    )

    def __init__(self) -> None:
        self._state_name = SandboxProcessState.NEW.value
        self._machine = Machine(
            model=self,
            states=[state.value for state in SandboxProcessState],
            initial=SandboxProcessState.NEW.value,
            ignore_invalid_triggers=False,
            auto_transitions=False,
            model_attribute="_state_name",
        )
        for transition in self._TRANSITIONS:
            self._machine.add_transition(
                f"_fsm_{transition['event']}",
                transition["source"].value,
                transition["dest"].value,
            )

    @property
    def state(self) -> SandboxProcessState:
        return SandboxProcessState(self._state_name)

    def _trigger(self, event: str) -> None:
        if not self._machine.dispatch(f"_fsm_{event}"):
            raise MachineError(
                "sandbox lifecycle transition rejected "
                f"event={event!r} state={self.state.value!r}"
            )

    def register_hub(self) -> None:
        self._trigger("register_hub")

    def spawn_child(self) -> None:
        self._trigger("spawn_child")

    def await_connected(self) -> None:
        self._trigger("await_connected")

    def receive_connected(self) -> None:
        self._trigger("receive_connected")

    def fail(self) -> None:
        if self.state is SandboxProcessState.FAILED:
            return
        self._trigger("fail")

    def close(self) -> None:
        if self.state is SandboxProcessState.CLOSED:
            return
        self._trigger("close")

    def cleanup_complete(self) -> None:
        self._trigger("cleanup_complete")


class SandboxControlProtocolError(RuntimeError):
    """Typed control-plane boundary failure for host<->sandbox parsing."""

    def __init__(
        self,
        *,
        operation: str,
        failure: SandboxBoundaryFailure,
    ) -> None:
        self.operation = operation
        self.location = failure.location
        self.reason = failure.reason
        self.context = failure.context
        super().__init__(f"{operation} failed: {failure.render()}")


def _control_boundary_context(
    *,
    task_id: str,
    operation: str,
    response_type: object | None,
    details: dict[str, object] | None = None,
) -> str:
    context_items = [
        f"task_id={task_id!r}",
        f"operation={operation!r}",
        f"response_type={response_type!r}",
    ]
    for key, value in (details or {}).items():
        context_items.append(f"{key}={value!r}")
    return " ".join(context_items)


def _described_namespace_buffers(
    raw: object, held_buffers: frozenset[NamespacePayloadChecksum]
) -> list[str | HeldNamespaceBuffer] | None:
    """Each buffer's segment uid, or the held buffer it names; None if malformed.

    A buffer named without a segment must be one of ``held_buffers``: the
    sandbox can name only what the Host offered.
    """

    if not isinstance(raw, list):
        return None
    described: list[str | HeldNamespaceBuffer] = []
    for entry in raw:
        if not isinstance(entry, dict):
            return None
        digest = entry.get("sha256")
        size = entry.get("size")
        uid = entry.get("shm_uid")
        if not isinstance(digest, str) or not isinstance(size, int):
            return None
        if isinstance(uid, str) and uid:
            described.append(uid)
            continue
        if uid is not None or digest not in held_buffers or size < 1:
            return None
        described.append(
            HeldNamespaceBuffer(
                payload_size=size, sha256=NamespacePayloadChecksum(digest)
            )
        )
    return described


def _control_failure(
    *,
    task_id: str,
    operation: str,
    reason: str,
    response_type: object | None,
    details: dict[str, object] | None = None,
) -> SandboxBoundaryFailure:
    return SandboxBoundaryFailure(
        location="perdura.infra.runtime.sandbox.process.SandboxProcess",
        reason=reason,
        context=_control_boundary_context(
            task_id=task_id,
            operation=operation,
            response_type=response_type,
            details=details,
        ),
    )


def _parse_control_response(
    *,
    task_id: str,
    operation: str,
    message: dict[str, Any],
    ok_type: str,
) -> Result[dict[str, Any], SandboxBoundaryFailure]:
    response_type = message.get("type")
    if not isinstance(response_type, str) or response_type == "":
        return Failure(
            _control_failure(
                task_id=task_id,
                operation=operation,
                reason="control response missing non-empty string type",
                response_type=response_type,
            )
        )
    error_value = message.get("error")
    if error_value not in (None, "") and not isinstance(error_value, str):
        return Failure(
            _control_failure(
                task_id=task_id,
                operation=operation,
                reason="control response error field must be a string when present",
                response_type=response_type,
                details={"error_type": type(error_value).__name__},
            )
        )
    if isinstance(error_value, str) and error_value:
        return Failure(
            _control_failure(
                task_id=task_id,
                operation=operation,
                reason=error_value,
                response_type=response_type,
            )
        )
    if response_type != ok_type:
        return Failure(
            _control_failure(
                task_id=task_id,
                operation=operation,
                reason=f"unexpected control response type expected={ok_type!r}",
                response_type=response_type,
            )
        )
    return Success(message)


def _unwrap_control_response(
    *,
    task_id: str,
    operation: str,
    message: dict[str, Any],
    ok_type: str,
) -> dict[str, Any]:
    parsed = _parse_control_response(
        task_id=task_id,
        operation=operation,
        message=message,
        ok_type=ok_type,
    )
    if isinstance(parsed, Failure):
        raise SandboxControlProtocolError(
            operation=operation,
            failure=parsed.failure(),
        )
    return parsed.unwrap()


@dataclass(frozen=True)
class SandboxLaunchConfig:
    task_dotenv: CapturedTaskDotenv
    # The directory holding the Context's `.venv`.
    environment_root: Path
    runtime_artifacts_root: Path
    media_inputs_root: Path
    workdir: Path
    private_root: Path
    security_config: SecurityConfig
    runtime_identity: str
    zmq_hub: IZmqHub
    host_environment: HostExecutionSnapshot
    context_id: ContextId
    run_id: RunId | None
    handle_classes: HandleClassRegistry
    storage_available: Callable[[], bool] | None = None
    shared_blob_owners_root: Path | None = None
    venv_python: Path | None = None
    python_runtime_source: Callable[[], Awaitable[PythonRuntimeSource]] | None = None
    silence_timeout: float = 30.0
    high_water_mark: int = 1000
    builtin_module_specs: tuple[BuiltinModuleSpec | dict[str, Any], ...] = field(
        default_factory=tuple
    )  # Type-boundary rationale: builtin tool bootstrap specs cross process boundary as JSON dicts
    top_level_tool_specs: tuple[ToolClassSpec | dict[str, Any], ...] = field(
        default_factory=tuple
    )  # Type-boundary rationale: top-level tool bootstrap specs cross process boundary as JSON dicts
    sandbox_ctx_setter_spec: CallableBindingSpec | dict[str, Any] | None = None
    timezone_name: str | None = None
    provider_env_mutators: tuple[ProviderSandboxEnvMutator, ...] = ()
    tool_docs_snapshot: ToolDocsSnapshot | dict[str, Any] | None = None
    sandbox_profile: SandboxProfile | None = None
    process_boundary: ResolvedProcessBoundary | None = None
    process_registry: ProcessRegistry | None = None
    egress_socket_path: Path | None = None
    # The Task egress authority is not carried here: it presents this Task's
    # declared trust anchors, which are only known once the Task's process
    # environment has been composed. Composing them here as well would make the
    # anchors the authority presents and the anchors the process receives two
    # derivations of one fact.
    network_admission: NetworkPermissionAdmission | None = None
    task_session_controlled_routes: tuple[TaskSessionControlledEgressRoute, ...] = ()
    process_home_registry: ProcessHomeRegistry | None = None
    filesystem_sources: FilesystemSourceRegistry | None = None
    filesystem_views: NativeFilesystemViews | None = None
    filesystem_ownership: tuple[PermissionRequirement, ...] = ()
    filesystem_bindings: tuple[PlannedFilesystemBinding, ...] = ()
    runtime_ipc_profile: Callable[[Path], CompiledRunSandboxProfile] | None = None
    execution_context_builder: NativeExecutionContextBuilder | None = None
    task_egress_upstream_proxy: TaskEgressUpstreamProxy | None = None
    # Pre-booted interpreters a Seatbelt launch may bind instead of starting one.
    spare_processes: SpareSandboxProcesses | None = None

    def __post_init__(self) -> None:
        if self.run_id is not None and self.network_admission is None:
            raise ValueError("Run launch requires its canonical network admission")
        if not self.runtime_identity:
            raise ValueError(
                "SandboxLaunchConfig.runtime_identity must be a non-empty runtime "
                f"identifier; got runtime_identity={self.runtime_identity!r} "
                f"workdir={self.workdir!r}"
            )
        if self.process_boundary is None:
            raise ValueError(
                "SandboxLaunchConfig.process_boundary must be resolved before "
                f"launch runtime_identity={self.runtime_identity!r}"
            )
        if self.task_session_controlled_routes and self.egress_socket_path is None:
            raise ValueError(
                "process.py:SandboxLaunchConfig: Task session controlled routes "
                "require an egress socket; "
                f"runtime_identity={self.runtime_identity!r} "
                f"routes={len(self.task_session_controlled_routes)}"
            )
        object.__setattr__(
            self,
            "builtin_module_specs",
            parse_builtin_module_specs(self.builtin_module_specs),
        )
        object.__setattr__(
            self,
            "top_level_tool_specs",
            parse_tool_class_specs(self.top_level_tool_specs),
        )
        object.__setattr__(
            self,
            "sandbox_ctx_setter_spec",
            (
                parse_callable_binding_spec(self.sandbox_ctx_setter_spec)
                if self.sandbox_ctx_setter_spec is not None
                else None
            ),
        )
        object.__setattr__(
            self,
            "tool_docs_snapshot",
            parse_tool_docs_snapshot(self.tool_docs_snapshot),
        )


# How long sending one CodeRun control message may wait for the transport.
_CODE_RUN_SEND_SECONDS = 30.0


class SandboxProcess:
    """Manages one sandboxed Python subprocess via ZMQ DEALER/ROUTER + PUSH/PULL.

    The subprocess uses a DEALER (identity=runtime_identity) to receive commands
    from the kernel ZMQHub's ROUTER, and a PUSH to send events to the hub's PULL.
    The hub owns the two permanent kernel-side sockets; this class owns only
    the subprocess handle and per-run state.

    ``runtime_identity`` is which boot this is -- the transport/hub-registration
    and runtime-artifact-naming identity -- not necessarily the owning Task's
    identity. It is `str(task_id)` for an ordinary Task attempt, and a distinct
    synthetic identity (e.g. `code-<operation_id>`) for a nested Code Resource
    run that must not collide with the Task's own live registration, hub
    identity, or process-home lease.

    Lifecycle:
        sandbox = SandboxProcess(
            SandboxLaunchConfig(
                environment_root=environment_root,
                runtime_artifacts_root=runtime_artifacts_root,
                media_inputs_root=media_inputs_root,
                workdir=workdir,
                private_root=workdir / ".perdura",
                security_config=config,
                context_id=context_id,
                run_id=run_id,
                runtime_identity=runtime_identity,
                zmq_hub=hub,
            )
        )
        await sandbox.start()
        ...
        result = await sandbox.exec_step(
            step_id=step_id,
            step_index=step_index,
            canonical_code=code,
        )
        ...
        await sandbox.aclose()
    """

    def __init__(
        self, launch: SandboxLaunchConfig, *, blob_store: SharedBlobStore | None = None
    ) -> None:
        """Own the launch and its supplied or newly allocated IPC blob store."""
        self._storage_available = launch.storage_available
        self._environment_root = launch.environment_root
        self._runtime_artifacts_root = launch.runtime_artifacts_root
        self._media_inputs_root = launch.media_inputs_root
        self._workdir = launch.workdir
        self._private_root = launch.private_root
        self._task_dotenv = launch.task_dotenv
        self._config = launch.security_config
        self._task_egress_upstream_proxy = launch.task_egress_upstream_proxy
        self._compute_ceilings = resolve_compute_ceilings(
            rlimit_as_mb=launch.security_config.rlimit_as_mb,
            rlimit_cpu_seconds=launch.security_config.rlimit_cpu_seconds,
        )
        self._host_environment = launch.host_environment
        self._process_home_registry = launch.process_home_registry
        self._process_home_lease: ProcessHomeLease | None = None
        self._filesystem_sources = launch.filesystem_sources
        self._filesystem_views = launch.filesystem_views
        self._filesystem_ownership = launch.filesystem_ownership
        self._runtime_ipc_profile = launch.runtime_ipc_profile
        self._filesystem_planned_bindings = launch.filesystem_bindings
        self._filesystem_intents: tuple[FilesystemBindIntent, ...] = ()
        self._native_filesystem_bindings: tuple[NativeFilesystemBinding, ...] = ()
        self._filesystem_denial_masks: tuple[NativeFilesystemDenialMask, ...] = ()
        self._filesystem_launch_lease: NativeFilesystemLaunchLease | None = None
        self._execution_context_builder = launch.execution_context_builder
        self._filesystem_view: HeldFilesystemView | None = None
        self._bootstrap_view: BootstrapViewObservation | None = None
        self._filesystem_anchors: list[HeldDirectoryAnchor | HeldFileAnchor] = []
        self._process_boundary = launch.process_boundary
        self._runtime_identity: str = launch.runtime_identity
        self._context_id = launch.context_id
        self._run_id = launch.run_id
        self._handle_classes = launch.handle_classes
        self._exec_trace_context: str | None = None
        self._exec_canonical_code: str | None = None
        self._exec_submission: SandboxSubmission | None = None
        # CodeRuns running at once, each named by its submission token.
        self._code_run_submissions: dict[str, SandboxSubmission] = {}
        self._code_run_futures: dict[str, asyncio.Future[SandboxCodeRunResult]] = {}
        # The host calls each running CodeRun made, which its end follows.
        self._code_run_syscalls: dict[str, set[asyncio.Task[None]]] = {}
        self._code_run_ends: dict[str, anyio.Event] = {}
        self._code_run_aborts: dict[str, SyscallHandlerStepAbort] = {}
        self._timezone_name: str | None = launch.timezone_name
        self._venv_python: Path | None = launch.venv_python or find_venv_python(
            launch.environment_root
        )
        self._python_runtime_source = launch.python_runtime_source
        self._silence_timeout = launch.silence_timeout
        self._high_water_mark = launch.high_water_mark
        self._hub: IZmqHub = launch.zmq_hub
        self._builtin_module_specs: tuple[BuiltinModuleSpec, ...] = (
            parse_builtin_module_specs(launch.builtin_module_specs)
        )
        self._top_level_tool_specs: tuple[ToolClassSpec, ...] = parse_tool_class_specs(
            launch.top_level_tool_specs
        )
        self._sandbox_ctx_setter_spec: CallableBindingSpec | None = (
            parse_callable_binding_spec(launch.sandbox_ctx_setter_spec)
            if launch.sandbox_ctx_setter_spec is not None
            else None
        )
        self._provider_env_mutators: tuple[ProviderSandboxEnvMutator, ...] = (
            launch.provider_env_mutators
        )
        self._tool_docs_snapshot: ToolDocsSnapshot | None = parse_tool_docs_snapshot(
            launch.tool_docs_snapshot
        )
        self._sandbox_profile: SandboxProfile | None = launch.sandbox_profile
        self._process_registry: ProcessRegistry | None = launch.process_registry
        self._spare_processes = launch.spare_processes
        self._egress_socket_path = launch.egress_socket_path
        self._network_admission = launch.network_admission
        self._task_session_controlled_routes = launch.task_session_controlled_routes
        self._egress_server: UnixEgressServer | None = None
        journal_directory = (
            blob_store.journal_directory
            if blob_store is not None
            else create_shared_blob_journal(
                launch.shared_blob_owners_root
                if launch.shared_blob_owners_root is not None
                else launch.runtime_artifacts_root / "shared-blob-owners"
            )
        )
        if journal_directory is None:
            raise ValueError(
                "Sandbox IPC blob store requires its owned journal directory"
            )
        self._namespace_ipc_store = (
            blob_store
            if blob_store is not None
            else SharedBlobStore(journal_directory=journal_directory)
        )
        self._allocation_domain_retired = False
        self._ipc_capability: str | None = None
        runtime_profile = self._sandbox_profile or SandboxProfile(profile_id="default")
        if self._runtime_ipc_profile is not None:
            prepared = self._runtime_ipc_profile(journal_directory)
            runtime_profile = prepared.profile
            self._filesystem_sources = prepared.sources
            self._filesystem_ownership = prepared.ownership
            self._filesystem_planned_bindings = prepared.bindings
        self._sandbox_profile = runtime_profile.model_copy(
            update={
                "shared_memory_namespace": self._namespace_ipc_store.namespace,
                "runtime_rw_paths": (
                    *runtime_profile.runtime_rw_paths,
                    *(
                        (str(journal_directory.resolve()),)
                        if self._runtime_ipc_profile is None
                        else ()
                    ),
                ),
                "file_scoped_grants": (
                    *runtime_profile.file_scoped_grants,
                    *(
                        (str(journal_directory.resolve()),)
                        if self._runtime_ipc_profile is None
                        else ()
                    ),
                ),
            }
        )
        self._python_value_repository: PythonValueRepository | None = None
        self._lifecycle = SandboxProcessLifecycle()
        self._bootstrap: ManagedProcess | None = None
        # The script the last launch command names, read when its child exits
        # before exporting its view.
        self._bootstrap_script: Path | None = None
        self._write_lock: asyncio.Lock = asyncio.Lock()
        # Pending exec: resolved when exec_result arrives
        self._pending_exec: (  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
            asyncio.Future[SandboxStepOutcome] | None
        ) = None
        # on_syscall is set by _Runner before exec_step
        self._on_syscall: OnSyscallCallback | None = None
        # Pending one-shot responses keyed by a unique seq string.
        self._pending_responses: dict[
            str, asyncio.Future[Any]
        ] = {}  # Type-boundary rationale: future payload determined by syscall handler at runtime
        self._seq_counter = _count()
        # In-flight _handle_syscall tasks — cancelled on close to prevent leaks
        self._syscall_tasks: set[asyncio.Task[None]] = set()
        self._execution_sequence_tasks: dict[int, asyncio.Task[None]] = {}
        # The sandbox peer does not repeat the Step deadline on its terminal
        # message.  Keep the host-side deadline available to the IPC reader
        # while it drains causally earlier execution messages.
        self._exec_deadline_at: float | None = None
        self._closing: bool = False
        self._close_finished: asyncio.Event = asyncio.Event()
        self._patch_config_path: Path | None = None
        self._pending_operation_ids: set[str] = set()
        # Set when the sandbox code awaiting a wait-only syscall stops waiting.
        self._abandoned_waits: dict[str, anyio.Event] = {}
        # Lock to prevent concurrent exec_step calls
        self._exec_lock: asyncio.Lock = asyncio.Lock()
        self._stderr_logger_task: asyncio.Task[None] | None = None
        self._exit_watcher_task: asyncio.Task[None] | None = None
        self._handshake_tasks: tuple[asyncio.Task[Any], ...] = ()
        self._expected_process_exit_reason: str | None = None
        self._startup_profile = SandboxStartProfile()
        self._pending_terminal_logs: list[
            dict[str, Any]
        ] = []  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        self._stderr_lines: list[str] = []
        self._boot_spawn_status = SandboxSpawnStatus.NOT_STARTED
        self._boot_handshake_status = SandboxHandshakeStatus.NOT_STARTED
        self._boot_cleanup_status = SandboxCleanupStatus.NOT_STARTED
        self._boot_spawn_ms = 0.0
        self._boot_connected_wait_ms = 0.0
        self._boot_ready_wait_ms = 0.0
        self._boot_error: SandboxBootError | None = None
        self._landlock_outcome = LandlockApplicationOutcome.UNKNOWN

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    @property
    def lifecycle_state(self) -> SandboxProcessState:
        return self._lifecycle.state

    async def _build_subprocess_cmd(self) -> list[str]:
        process_boundary = self._process_boundary
        if process_boundary is None:
            raise RuntimeError(
                f"[sandbox] process boundary missing for task_id={self._runtime_identity!r}"
            )
        process_registry = self._process_registry
        if process_registry is None:
            raise RuntimeError(
                "SandboxProcess._build_subprocess_cmd: process registry is required; "
                f"task_id={self._runtime_identity!r}"
            )
        if self._python_runtime_source is None:
            raise RuntimeError(
                "Sandbox dependency probes require their sealed runtime owner"
            )
        python_runtime_source = await self._python_runtime_source()
        self._bootstrap_script = isolated_bootstrap_script(python_runtime_source)
        return await build_subprocess_cmd(
            venv_python=self._venv_python,
            python_runtime_source=python_runtime_source,
            workdir=self._workdir,
            chdir=self._workdir,
            cmd_addr=self._hub.cmd_addr,
            evt_addr=self._hub.evt_addr,
            runtime_identity=self._runtime_identity,
            runtime_artifacts_root=self._runtime_artifacts_root,
            process_boundary=process_boundary,
            process_registry=process_registry,
            sandbox_profile=self._sandbox_profile,
            egress_socket_path=self._egress_socket_path,
            file_bindings=self._native_filesystem_bindings,
            file_denial_masks=self._filesystem_denial_masks,
        )

    async def _read_stderr_snippet(self, max_bytes: int = 4096) -> str:
        """Read available stderr from the subprocess after it has exited.

        Returns up to max_bytes decoded as UTF-8 (errors replaced).
        Returns empty string if stderr is unavailable or the read times out.
        """
        buffered_stderr = "\n".join(self._stderr_lines)
        remaining_stderr = (
            await self._bootstrap.read_stderr_snippet(max_bytes)
            if self._bootstrap is not None
            else ""
        )
        combined_stderr = "\n".join(
            part for part in (buffered_stderr, remaining_stderr) if part
        )
        if len(combined_stderr.encode("utf-8")) <= max_bytes:
            return combined_stderr
        return combined_stderr.encode("utf-8")[-max_bytes:].decode(
            "utf-8", errors="replace"
        )

    def _make_patch_config(self) -> dict[str, Any]:
        return build_patch_config(
            workdir=self._workdir,
            private_root=self._private_root,
            runtime_artifacts_root=self._runtime_artifacts_root,
            environment_root=self._environment_root,
            media_inputs_root=self._media_inputs_root,
            shared_blob_journal_directory=self._namespace_ipc_store.journal_directory,
            security_config=self._config,
            compute_ceilings=self._compute_ceilings,
            high_water_mark=self._high_water_mark,
            builtin_module_specs=self._builtin_module_specs,
            top_level_tool_specs=self._top_level_tool_specs,
            sandbox_ctx_setter_spec=self._sandbox_ctx_setter_spec,
            context_id=self._context_id,
            run_id=self._run_id,
            timezone_name=self._timezone_name,
            tool_docs_snapshot=self._tool_docs_snapshot,
            sandbox_profile=self._sandbox_profile,
            process_boundary_guarantees=(
                tuple(
                    guarantee.value for guarantee in self._process_boundary.guarantees
                )
                if self._process_boundary is not None
                else ()
            ),
            sandbox_mode=(
                self._process_boundary.mode
                if self._process_boundary is not None
                else SandboxMode.WORKSPACE_WRITE
            ),
            isolation_released=(
                self._process_boundary is not None
                and self._process_boundary.isolation_released
            ),
        )

    async def _acquire_process_home(self) -> ProcessHomeLease | None:
        """Claim this Task's copy-on-write Host home before the child spawns."""

        profile = self._sandbox_profile
        process_home = None if profile is None else profile.process_home
        if process_home is None:
            return None
        if self._process_home_registry is None:
            raise ProcessHomeUnavailable(
                "process.py:SandboxProcess._acquire_process_home: a profile with "
                "a copy-on-write Host home needs the registry that owns the Task "
                f"namespace; task_id={self._runtime_identity!r} "
                f"host_home={process_home.host_home!r}"
            )
        if self._process_home_lease is not None:
            return self._process_home_lease
        lease = await self._process_home_registry.acquire(
            runtime_identity=self._runtime_identity,
            process_home=process_home,
            profile=profile,
        )
        self._process_home_lease = lease
        return lease

    async def _release_process_home(self) -> None:
        lease = self._process_home_lease
        if lease is None:
            return
        await lease.release()
        self._process_home_lease = None

    def _make_sandbox_env(self) -> dict[str, str]:
        process_boundary = self._process_boundary
        if process_boundary is None:
            raise RuntimeError(
                "process.py:SandboxProcess._make_sandbox_env: process boundary "
                f"missing for task_id={self._runtime_identity!r}"
            )
        if self._ipc_capability is None:
            raise RuntimeError(
                "Sandbox peer registration must precede environment composition"
            )
        patch_config = {
            **self._make_patch_config(),
            "ipc_capability": self._ipc_capability,
        }
        patch_config_path = self._write_patch_config_file(patch_config)
        return build_sandbox_env(
            host_environment=self._host_environment,
            host_execution=self._config.host_execution,
            cmd_addr=self._hub.cmd_addr,
            evt_addr=self._hub.evt_addr,
            patch_config_path=patch_config_path,
            runtime_identity=self._runtime_identity,
            blob_namespace=self._namespace_ipc_store.namespace,
            provider_env_mutators=self._provider_env_mutators,
            task_dotenv=self._task_dotenv,
            workdir=self._workdir,
            timezone_name=self._timezone_name,
            isolation_released=process_boundary.isolation_released,
        )

    def _write_patch_config_file(self, patch_config: dict[str, Any]) -> Path:
        # Bootstrap must read this file before the runtime bridge is fully
        # installed, so it lives under the mounted workdir surface, inside the
        # Task runtime artifact tree, kept beside workdir so it stays out of
        # workdir change events.
        patch_config_path = sandbox_patch_config_path(
            self._runtime_artifacts_root, self._runtime_identity
        )
        self._patch_config_path = write_patch_config_file(
            patch_config_path,
            patch_config=patch_config,
        )
        return self._patch_config_path

    def _write_sandbox_profile_file(self, cmd: list[str]) -> None:
        """Persist the rendered sandbox launch profile for offline diagnostics.

        The launch cmd *is* the isolation profile: for bwrap the full
        --bind/--ro-bind/--unshare argument list, for seatbelt the inline SBPL
        passed via ``-p``. It is written to the Task runtime artifact tree
        and deliberately not cleaned up, so a support bundle can show exactly how
        the sandbox was confined. Best-effort: a write failure must never block
        the sandbox boot.
        """
        boundary = self._process_boundary
        boundary_kind = boundary.kind.value if boundary is not None else "unknown"
        guarantee_values = (
            ",".join(guarantee.value for guarantee in boundary.guarantees)
            if boundary is not None
            else ""
        )
        lines = (
            f"# sandbox launch profile task_id={self._runtime_identity}",
            f"# process_boundary={boundary_kind}",
            f"# sandbox_mode={boundary.mode.value if boundary is not None else 'unknown'}",
            f"# isolation_released={boundary.isolation_released if boundary is not None else False}",
            f"# degradation_code={boundary.degradation.code.value if boundary is not None and boundary.degradation is not None else ''}",
            f"# degradation_detail={boundary.degradation.detail if boundary is not None and boundary.degradation is not None else ''}",
            f"# semantic_guarantees={guarantee_values}",
            "# each line below is one launch argument (arg[0] is the executable)",
            "",
            *cmd,
            "",
        )
        profile_path = sandbox_profile_path(
            self._runtime_artifacts_root, self._runtime_identity
        )
        try:
            make_directories(profile_path.parent)
            profile_path.write_text("\n".join(lines), encoding="utf-8")
        except OSError as exc:
            logger.debug(
                "[sandbox] failed to persist sandbox profile "
                f"task_id={self._runtime_identity}: {exc}"
            )

    def _reset_boot_state(self) -> None:
        self._boot_spawn_status = SandboxSpawnStatus.NOT_STARTED
        self._boot_handshake_status = SandboxHandshakeStatus.NOT_STARTED
        self._boot_cleanup_status = SandboxCleanupStatus.NOT_STARTED
        self._boot_spawn_ms = 0.0
        self._boot_connected_wait_ms = 0.0
        self._boot_ready_wait_ms = 0.0
        self._boot_error = None
        self._landlock_outcome = LandlockApplicationOutcome.UNKNOWN

    def _record_landlock_outcome(self, ready_payload: dict[str, Any]) -> None:
        """Carry this Task's own real Landlock outcome back from the sandbox.

        Reuses the existing `sandbox_ready` boot handshake payload rather than
        opening a second channel. A missing or unrecognised value -- an older
        sandbox build that predates this field -- stays `UNKNOWN` rather than
        being read as either `APPLIED` or `FAILED`; nothing here assumes an
        answer it was not given.
        """
        raw_outcome = ready_payload.get("landlock_outcome")
        try:
            outcome = (
                LandlockApplicationOutcome(raw_outcome)
                if isinstance(raw_outcome, str)
                else LandlockApplicationOutcome.UNKNOWN
            )
        except ValueError:
            outcome = LandlockApplicationOutcome.UNKNOWN
        self._landlock_outcome = outcome

    def _boot_state(self) -> SandboxBootState:
        boundary = self._process_boundary
        backend = boundary.kind.value if boundary is not None else "unknown"
        guarantees = (
            tuple(guarantee.value for guarantee in boundary.guarantees)
            if boundary is not None
            else ()
        )
        return SandboxBootState(
            schema_version=_SANDBOX_BOOT_SCHEMA_VERSION,
            task_id=self._runtime_identity,
            backend=backend,
            semantic_guarantees=guarantees,
            landlock_outcome=self._landlock_outcome,
            lifecycle_state=self._lifecycle.state,
            spawn_status=self._boot_spawn_status,
            handshake_status=self._boot_handshake_status,
            connection_deadline_seconds=self._silence_timeout,
            cleanup_status=self._boot_cleanup_status,
            cleanup_deadline_seconds=_SANDBOX_CLEANUP_DEADLINE_S,
            bounded_durations_ms=SandboxBootDurations(
                spawn=self._boot_spawn_ms,
                connection_wait=self._boot_connected_wait_ms,
                ready_wait=self._boot_ready_wait_ms,
            ),
            compute_ceilings=self._compute_ceilings,
            boot_error=self._boot_error,
        )

    def _write_boot_state(self) -> None:
        if self._storage_available is not None and not self._storage_available():
            return
        boot_path = sandbox_boot_path(
            self._runtime_artifacts_root, self._runtime_identity
        )
        temporary_path = boot_path.with_suffix(".json.tmp")
        try:
            make_directories(boot_path.parent)
            temporary_path.write_text(
                self._boot_state().model_dump_json(indent=2) + "\n",
                encoding="utf-8",
            )
            temporary_path.replace(boot_path)
        except OSError as exc:
            logger.debug(
                "[sandbox] failed to persist sandbox boot state "
                f"task_id={self._runtime_identity}: {exc}"
            )

    def _record_boot_error(
        self,
        *,
        code: SandboxBootErrorCode,
        reason: str,
        observed_condition: str,
        bounded_stderr: str | None = None,
        child_returncode: int | None = None,
    ) -> None:
        boundary = self._process_boundary
        self._boot_error = SandboxBootError(
            code=code,
            location="perdura.infra.runtime.sandbox.process.SandboxProcess.start",
            reason=reason,
            task_id=self._runtime_identity,
            backend=boundary.kind.value if boundary is not None else "unknown",
            lifecycle_state=self._lifecycle.state,
            expected_condition="ROUTER receives one ZMQ CONNECTED before the deadline",
            observed_condition=observed_condition,
            connection_deadline_seconds=self._silence_timeout,
            cleanup_deadline_seconds=_SANDBOX_CLEANUP_DEADLINE_S,
            bounded_stderr=bounded_stderr,
            child_returncode=child_returncode,
        )
        self._write_boot_state()

    def _emit_boot_span(self, started_at_ns: int) -> None:
        """Record one span covering this boot, successful or failed.

        AOP seam: the boot timings and the child's own startup profile were
        written to a state file that each boot overwrites, so there was no
        history to compare a slow or failing boot against. The span is emitted
        with explicit timestamps at the two exits of `start`, which keeps the
        boot control flow untouched.
        """
        profile = self._startup_profile
        attributes: dict[str, str | int | float] = {
            "perdura.runtime_identity": self._runtime_identity,
            "sandbox.spawn_ms": self._boot_spawn_ms,
            "sandbox.connected_wait_ms": self._boot_connected_wait_ms,
            "sandbox.spawn_status": self._boot_spawn_status.value,
            "sandbox.handshake_status": self._boot_handshake_status.value,
            "sandbox.bootstrap_entry_ms": profile.bootstrap_entry_ms,
            "sandbox.pre_main_ms": profile.pre_main_ms,
            "sandbox.module_import_ms": profile.module_import_ms,
            "sandbox.zmq_init_ms": profile.zmq_init_ms,
            "sandbox.dealer_connect_ms": profile.dealer_connect_ms,
            "sandbox.connected_send_ms": profile.connected_send_ms,
            "sandbox.ready_send_ms": profile.ready_send_ms,
            "sandbox.ready_wait_ms": profile.ready_wait_ms,
        }
        if self._run_id is not None:
            attributes["perdura.run_id"] = str(self._run_id)
            attributes["perdura.context_id"] = str(self._context_id)
        boot_error = self._boot_error
        if boot_error is not None:
            attributes["sandbox.boot_error_code"] = boot_error.code.value
            if boot_error.child_returncode is not None:
                attributes["sandbox.child_returncode"] = boot_error.child_returncode
            if boot_error.bounded_stderr:
                attributes["sandbox.child_stderr"] = boot_error.bounded_stderr
        span = get_tracer().start_span(
            "sandbox.boot",
            start_time=started_at_ns,
            attributes=attributes,
        )
        if boot_error is not None:
            span.set_status(StatusCode.ERROR, description=boot_error.reason)
        span.end()

    async def start(self) -> None:
        boot_started_at_ns = time.time_ns()
        logger.debug(
            f"[sandbox] starting subprocess workdir={self._workdir} task_id={self._runtime_identity}"
        )
        if provider_stop_marked():
            # Already-marked host stop admits no new child. A lifecycle that
            # has not spawned still releases the journal it owns. A boot that
            # already finished is not in NEW, and this refusal does not kill it.
            if self._lifecycle.state is SandboxProcessState.NEW:
                await self.aclose()
            raise SandboxCrashError(
                f"{_HOST_STOP_BOOT_REASON} task_id={self._runtime_identity!r}"
            )
        if self._lifecycle.state is SandboxProcessState.CLOSED:
            if not self._allocation_domain_retired:
                raise MachineError("Sandbox allocation domain release is unconfirmed")
            previous_directory = self._namespace_ipc_store.journal_directory
            if previous_directory is None:
                raise RuntimeError(
                    "Sandbox has no owned shared-memory allocation domain"
                )
            directory = create_shared_blob_journal(previous_directory.parent)
            self._namespace_ipc_store = SharedBlobStore(journal_directory=directory)
            self._allocation_domain_retired = False
            if self._sandbox_profile is not None:
                if self._runtime_ipc_profile is not None:
                    prepared = self._runtime_ipc_profile(directory)
                    self._sandbox_profile = prepared.profile.model_copy(
                        update={
                            "shared_memory_namespace": self._namespace_ipc_store.namespace
                        }
                    )
                    self._filesystem_sources = prepared.sources
                    self._filesystem_ownership = prepared.ownership
                    self._filesystem_planned_bindings = prepared.bindings
                else:
                    self._replace_standalone_ipc_profile(previous_directory, directory)
            self._lifecycle = SandboxProcessLifecycle()
        if self._lifecycle.state is not SandboxProcessState.NEW:
            raise MachineError(
                "SandboxProcess.start requires a fresh lifecycle "
                f"task_id={self._runtime_identity!r} state={self._lifecycle.state.value!r}"
            )
        await self._start_fresh_lifecycle(boot_started_at_ns)

    def _replace_standalone_ipc_profile(
        self, previous_directory: Path, directory: Path
    ) -> None:
        if self._sandbox_profile is not None:
            self._sandbox_profile = self._sandbox_profile.model_copy(
                update={
                    "runtime_rw_paths": (
                        *(
                            path
                            for path in self._sandbox_profile.runtime_rw_paths
                            if path != str(previous_directory.resolve())
                        ),
                        str(directory.resolve()),
                    ),
                    "shared_memory_namespace": self._namespace_ipc_store.namespace,
                    "file_scoped_grants": (
                        *(
                            path
                            for path in self._sandbox_profile.file_scoped_grants
                            if path != str(previous_directory.resolve())
                        ),
                        str(directory.resolve()),
                    ),
                }
            )

    async def _start_fresh_lifecycle(self, boot_started_at_ns: int) -> None:
        self._closing = False
        self._close_finished = asyncio.Event()
        self._reset_boot_state()
        spawn_attempted = [False]

        # Lazily ensure the hub is started (binds ROUTER + PULL, starts reader task).
        await self._hub.ensure_started()
        logger.debug(
            f"[sandbox] hub connected, registering handler task_id={self._runtime_identity}"
        )

        # Register this task_id with the hub before spawning so the reader task
        # can dispatch CONNECTED and subsequent events to _dispatch_message.
        self._namespace_ipc_store.prepare()
        self._ipc_capability = self._hub.register(
            self._runtime_identity, self._dispatch_message
        ).token
        self._lifecycle.register_hub()
        ownership = _UnfinishedBootOwnership()
        boot_scope = anyio.CancelScope()
        watch_task: asyncio.Task[None] | None = None
        if provider_stop_bound():
            watch_task = asyncio.get_running_loop().create_task(
                self._watch_host_stop(boot_scope, ownership),
                name="sandbox-boot-host-stop",
            )
        try:
            try:
                with boot_scope:
                    await self._boot_child(
                        ownership,
                        boot_started_at_ns=boot_started_at_ns,
                        spawn_attempted=spawn_attempted,
                    )
                if boot_scope.cancelled_caught and not ownership.finished:
                    self._cancel_unfinished_boot(
                        observed_condition=(
                            "shared host stop marked during an unfinished sandbox boot"
                        )
                    )
            finally:
                await self._finish_host_stop_watch(watch_task, ownership)
        except BaseException as exc:
            await self._handle_boot_failure(
                exc,
                spawn_attempted=spawn_attempted[0],
                boot_started_at_ns=boot_started_at_ns,
            )
            raise

    async def _boot_child(
        self,
        ownership: _UnfinishedBootOwnership,
        *,
        boot_started_at_ns: int,
        spawn_attempted: list[bool],
    ) -> None:
        logger.debug(f"[sandbox] building env task_id={self._runtime_identity}")
        env = self._make_sandbox_env()
        await self._start_egress_server(env)
        logger.debug(
            f"[sandbox] env built, building cmd task_id={self._runtime_identity}"
        )
        await self._acquire_filesystem_bindings()
        cmd = await self._build_subprocess_cmd()
        self._write_sandbox_profile_file(cmd)
        logger.debug(
            f"[sandbox] spawning subprocess task_id={self._runtime_identity} cmd[0]={cmd[0]!r}"
        )
        spawn_started_at = time.monotonic()
        spawn_attempted[0] = True
        proc = await self._spawn_bootstrap(cmd, env)
        self._lifecycle.spawn_child()
        spawn_ms = (time.monotonic() - spawn_started_at) * 1000.0
        self._boot_spawn_status = SandboxSpawnStatus.SPAWNED
        self._boot_spawn_ms = spawn_ms
        self._write_boot_state()

        logger.debug(
            f"[sandbox] subprocess spawned pid={proc.pid} task_id={self._runtime_identity}"
        )

        loop = asyncio.get_running_loop()
        # Like the exit watcher below, this outlives whatever Step happened
        # to start the sandbox, so it carries no Step identity of its own.
        self._stderr_logger_task = loop.create_task(
            self._stderr_logger(),
            name="sandbox-stderr-logger",
            context=contextvars.Context(),
        )
        connection_task = loop.create_task(
            self._hub.await_connected(self._runtime_identity, timeout=0),
            name="sandbox-handshake-connected",
        )
        ready_task = loop.create_task(
            self._hub.await_ready(self._runtime_identity, timeout=0),
            name="sandbox-handshake-ready",
        )
        exit_task = loop.create_task(
            proc.wait(),
            name="sandbox-handshake-exit",
        )
        # Owned by the instance, not by this frame: a close entered from
        # anywhere cancels them through the one path that cancels every
        # other task this process owns.
        self._handshake_tasks = (connection_task, ready_task, exit_task)
        self._lifecycle.await_connected()
        self._boot_handshake_status = SandboxHandshakeStatus.AWAITING_CONNECTION
        self._write_boot_state()
        timeout = self._silence_timeout if self._silence_timeout > 0 else None
        if timeout is None:
            logger.warning(
                "[sandbox] ZMQ handshake timeout is disabled "
                f"(sandbox_silence_timeout={self._silence_timeout!r}); will wait "
                f"indefinitely for CONNECTED task_id={self._runtime_identity}"
            )
        logger.debug(
            f"[sandbox] awaiting sandbox transport task_id={self._runtime_identity} "
            f"timeout={timeout}"
        )
        boot_deadline = None if timeout is None else time.monotonic() + timeout

        connection_payload, connected_wait_ms = await self._await_boot_connected(
            connection_task, exit_task, boot_deadline
        )
        ready_payload = await self._await_boot_ready(
            ready_task, exit_task, boot_deadline
        )
        if not ownership.claim_completion():
            self._cancel_unfinished_boot(
                observed_condition=(
                    "shared host stop marked before the sandbox boot finished"
                )
            )
        self._finish_boot(
            connection_payload=connection_payload,
            ready_payload=ready_payload,
            spawn_ms=spawn_ms,
            connected_wait_ms=connected_wait_ms,
            boot_started_at_ns=boot_started_at_ns,
        )

    async def _watch_host_stop(
        self,
        scope: anyio.CancelScope,
        ownership: _UnfinishedBootOwnership,
    ) -> None:
        """Cancel an unfinished boot when the bound host stop is marked.

        Started only when a stop is already bound. A silence timeout of zero
        disables the handshake deadline, not this watch, and a positive
        silence bound is not this watch's lifetime. The wait is the existing
        provider-stop event with ``move_on_after``'s unbounded deadline.
        Boot completion or failure cancels this task. It does not arm a
        shutdown clock.
        """

        marked = await wait_for_provider_stop(math.inf)
        if marked and ownership.stop_owns_unfinished():
            scope.cancel()

    async def _finish_host_stop_watch(
        self,
        watch_task: asyncio.Task[None] | None,
        ownership: _UnfinishedBootOwnership,
    ) -> None:
        if watch_task is None:
            return
        if not watch_task.done():
            watch_task.cancel()
        with anyio.CancelScope(shield=True):
            outcome = await asyncio.gather(watch_task, return_exceptions=True)
        error = outcome[0]
        if isinstance(error, asyncio.CancelledError) or error is None:
            return
        logger.error(
            "[sandbox] host-stop watch failed task_id={}: {}",
            self._runtime_identity,
            error,
        )
        # A boot exception already in flight owns the close. Replacing it
        # would drop the failure that `_handle_boot_failure` has to reap.
        if not ownership.finished and sys.exception() is None:
            raise error

    def _cancel_unfinished_boot(self, *, observed_condition: str) -> None:
        if self._boot_error is None:
            if self._boot_spawn_status is not SandboxSpawnStatus.NOT_STARTED:
                self._boot_handshake_status = SandboxHandshakeStatus.CANCELLED
            self._record_boot_error(
                code=SandboxBootErrorCode.BOOT_CANCELLED,
                reason=_HOST_STOP_BOOT_REASON,
                observed_condition=observed_condition,
            )
        raise SandboxCrashError(
            f"{_HOST_STOP_BOOT_REASON} task_id={self._runtime_identity!r}"
        )

    async def _wait_boot_or_host_stop[T](
        self,
        tasks: list[asyncio.Task[T]],
        boot_deadline: float | None,
    ) -> tuple[set[asyncio.Task[T]], set[asyncio.Task[T]], bool]:
        """Race the boot tasks against the bound host stop.

        The stop wait uses the boot deadline that is already in force. A stop
        that wins before the child connects or becomes ready is reported
        separately from a transport timeout.
        """

        stop_task: asyncio.Task[bool] | None = None
        waiting: list[asyncio.Task[T] | asyncio.Task[bool]] = list(tasks)
        if provider_stop_bound():
            remaining = _remaining_boot_timeout(boot_deadline)
            # A zero window cannot see a later mark. Treating that immediate
            # false result as a completed waiter would end an indefinite
            # handshake. An already-marked stop is still admission.
            if remaining is None or remaining <= 0.0:
                if provider_stop_marked():
                    return set(), set(tasks), True
            else:
                stop_task = asyncio.get_running_loop().create_task(
                    wait_for_provider_stop(remaining),
                    name="sandbox-boot-host-stop-wait",
                )
                waiting.append(stop_task)
        try:
            done, pending = await asyncio.wait(
                waiting,
                return_when=asyncio.FIRST_COMPLETED,
                timeout=_remaining_boot_timeout(boot_deadline),
            )
        finally:
            if stop_task is not None and not stop_task.done():
                stop_task.cancel()
                with anyio.CancelScope(shield=True):
                    await asyncio.gather(stop_task, return_exceptions=True)
        stop_won = False
        if stop_task is not None:
            if stop_task in done and not stop_task.cancelled():
                watch_error = stop_task.exception()
                if watch_error is not None:
                    raise watch_error
                stop_won = stop_task.result() is True
        # Select only the caller's original tasks: the stop watcher carries a
        # different result type and never becomes a boot result.
        return (
            {task for task in tasks if task in done},
            {task for task in tasks if task in pending},
            stop_won,
        )

    async def _start_egress_server(self, env: dict[str, str]) -> None:
        # The bridge is opened against the environment this process is
        # spawned with, so the anchors a Task declared reach its Python
        # process and the authority acting for it as one composition.
        if self._egress_socket_path is not None:
            task_egress = TaskEgressAuthority(
                admission=self._network_admission,
                task_environment=env,
                isolation_released=(
                    self._process_boundary is not None
                    and self._process_boundary.isolation_released
                ),
                upstream_proxy=self._task_egress_upstream_proxy,
            )
            self._egress_server = UnixEgressServer(
                path=self._egress_socket_path,
                authority=TaskSessionEgressRouter(
                    task_egress=task_egress,
                    routes=TaskSessionNetworkRoutes(
                        controlled=self._task_session_controlled_routes,
                    ),
                ),
            )
            await self._egress_server.start()

    def publication_view(self) -> tuple[HeldFilesystemView, SandboxProfile]:
        """Return this process's retained native file view and launch storage policy."""
        view = self._filesystem_view
        profile = self._sandbox_profile
        if view is None or profile is None:
            raise PermissionError("The managed process has no live publication view")
        return view, profile

    async def _acquire_filesystem_bindings(self) -> None:
        if self._filesystem_launch_lease is not None:
            self._filesystem_launch_lease.require_current()
            return
        if (
            self._filesystem_views is not None
            and self._run_id is not None
            and self._execution_context_builder is None
        ):
            raise RuntimeError("Native view requires its bound execution context")
        process_home_lease = await self._acquire_process_home()
        sources = self._filesystem_sources
        profile = self._sandbox_profile
        if sources is None or profile is None:
            raise RuntimeError("Sandbox launch requires its compiled filesystem plan")
        lease = NativeFilesystemLaunchLease.acquire(
            sources=sources,
            bindings=self._filesystem_planned_bindings,
            profile=profile,
            process_home_lease=process_home_lease,
            constructor_private_tmp=self._constructor_private_tmp(),
        )
        self._filesystem_launch_lease = lease
        self._filesystem_intents = lease.intents
        self._native_filesystem_bindings = lease.file_bindings
        self._filesystem_denial_masks = lease.file_denial_masks

    def _constructor_private_tmp(self) -> bool:
        boundary = self._process_boundary
        return (
            boundary is not None
            and boundary.kind is ProcessBoundaryKind.BWRAP
            and not boundary.isolation_released
        )

    def _visible_source_intents(
        self, observation: BootstrapViewObservation
    ) -> tuple[FilesystemBindIntent, ...]:
        profile = self._sandbox_profile
        root = HeldDirectoryAnchor(observation.root)
        try:
            visible: list[FilesystemBindIntent] = []
            for intent in self._filesystem_intents:
                if profile is not None and any(
                    boundary.refuses(str(intent.view_root))
                    for boundary in profile.file_refusals
                ):
                    continue
                required = intent.identity.namespace is FilesystemNamespace.TASK or any(
                    binding.destination.path == str(intent.view_root)
                    for binding in self._native_filesystem_bindings
                )
                if profile is not None:
                    required = required or any(
                        intent.view_root.is_relative_to(path)
                        or Path(path).is_relative_to(intent.view_root)
                        for path in (
                            *profile.read_only_paths,
                            *profile.runtime_rw_paths,
                        )
                    )
                if required:
                    visible.append(intent)
                    continue
                intent.backing.require_current()
                try:
                    target = walk_anchored(root, str(intent.view_root))
                except FileNotFoundError:
                    # The explicit Host service retains the actual origin, but
                    # an unrenderable positive rule is not native visibility.
                    continue
                try:
                    if (
                        target.canonical_path == intent.view_root
                        and target._held.identity == intent.backing._held.identity
                    ):
                        visible.append(intent)
                finally:
                    target.close()
            return tuple(visible)
        finally:
            root.close()

    def _bind_spare(
        self,
        cmd: list[str],
        env: dict[str, str],
        process_home_lease: ProcessHomeLease | None,
    ) -> BoundSpare | None:
        """Bind a pre-booted spare to exactly this Seatbelt launch, if one fits.

        Only a `sandbox-exec -p` launch has a profile a spare can apply to
        itself. Seatbelt renders that profile from paths and never reads the
        source descriptors a bwrap launch mounts, so a bound spare is given
        none. A launch that joins a Task namespace, or whose environment
        holds anything beyond the Host-wide part and this launch's own names
        (a Task's dotenv), starts its own process.
        """
        spares = self._spare_processes
        boundary = self._process_boundary
        if (
            spares is None
            or not spares.enabled
            or boundary is None
            or boundary.kind is not ProcessBoundaryKind.SEATBELT
            or boundary.executable is None
            or boundary.isolation_released
            or len(cmd) < 4
            or cmd[:2] != [str(boundary.executable), "-p"]
        ):
            return None
        launch = SpareLaunch.of(tuple(cmd[3:]), self._spare_environment())
        if process_home_lease is not None or without_launch_environment(env) != dict(
            launch.environment
        ):
            spares.replenish(launch)
            return None
        return spares.bind(
            launch, cwd=str(self._workdir), environment=env, profile=cmd[2]
        )

    def _spare_environment(self) -> dict[str, str]:
        """The Host-wide sandbox environment: this launch's without the Task."""
        process_boundary = self._process_boundary
        return without_launch_environment(
            build_sandbox_env(
                host_environment=self._host_environment,
                host_execution=self._config.host_execution,
                cmd_addr=self._hub.cmd_addr,
                evt_addr=self._hub.evt_addr,
                patch_config_path=Path("/dev/null"),
                runtime_identity="",
                blob_namespace="",
                provider_env_mutators=self._provider_env_mutators,
                task_dotenv=CapturedTaskDotenv(job_text=None, task_text=None),
                workdir=None,
                timezone_name=None,
                isolation_released=process_boundary is not None
                and process_boundary.isolation_released,
            )
        )

    async def _bootstrap_view_or_exit(
        self, receiver: socket.socket, bootstrap: ManagedProcess
    ) -> None:
        """Wait for the child's exported view, or for the child to exit first.

        The export end is the child's standard output, so the channel's end of
        stream follows every process holding that descriptor, not the child.
        A close that kills the child while this wait is pending ends it through
        the child's own exit.
        """

        async with anyio.create_task_group() as group:

            async def _child_exited() -> None:
                await bootstrap.wait()
                group.cancel_scope.cancel()

            group.start_soon(_child_exited)
            await anyio.wait_readable(receiver)
            group.cancel_scope.cancel()
        # A selector, not select(): a Host with many Contexts open numbers
        # its descriptors past select()'s FD_SETSIZE.
        with selectors.DefaultSelector() as probe:
            probe.register(receiver, selectors.EVENT_READ)
            readable = probe.select(0)
        if not readable:
            raise await self._bootstrap_exit_error(bootstrap)

    async def _bootstrap_exit_error(
        self, bootstrap: ManagedProcess
    ) -> SandboxCrashError | TaskEnvironmentUnavailable:
        # The exporter can close its socket before the broker reports the exit.
        returncode = await bootstrap.wait()
        # The stderr logger starts only after the export. The child's report is
        # still unread in its pipe.
        stderr_snippet = await bootstrap.read_stderr_snippet()
        self._record_boot_error(
            code=SandboxBootErrorCode.EXITED_BEFORE_CONNECTION,
            reason=(
                "Sandbox subprocess exited before exporting its bootstrap "
                f"view with rc={returncode}"
            ),
            observed_condition="child process exited before exporting its bootstrap view",
            bounded_stderr=stderr_snippet or None,
            child_returncode=returncode,
        )
        script = self._bootstrap_script
        if returncode == RUNTIME_UNIMPORTABLE_EXIT_CODE or (
            script is not None and not await anyio.Path(script).is_file()
        ):
            # Neither an unimportable runtime nor a missing script can start on retry.
            return TaskEnvironmentUnavailable(
                "the sandbox runtime cannot start its bootstrap; "
                f"returncode={returncode!r}\n"
                f"stderr: {stderr_snippet or '(empty)'}"
            )
        return SandboxCrashError(
            "sandbox child exited before exporting its bootstrap view "
            f"task_id={self._runtime_identity!r} "
            f"returncode={returncode!r}\n"
            f"stderr: {stderr_snippet or '(empty)'}",
            returncode=returncode,
        )

    async def _spawn_bootstrap(
        self, cmd: list[str], env: dict[str, str]
    ) -> ManagedProcess:
        await self._acquire_filesystem_bindings()
        process_home_lease = self._process_home_lease
        process_registry = self._process_registry
        if process_registry is None:
            raise RuntimeError("sandbox process requires a process registry")
        sources = self._filesystem_sources
        if sources is None:
            raise RuntimeError("Sandbox source intent is unavailable")
        receiver, sender = bootstrap_view_channel()
        try:
            # ``start`` already refused a stop that was marked on entry. The
            # awaits since then are a later admission. A mark that is visible
            # here must not be submitted. A mark that arrives after the broker
            # has accepted the spawn still belongs to that spawn's cancellation
            # owner, which reaps the child before ``_bootstrap`` is assigned.
            if provider_stop_marked():
                self._cancel_unfinished_boot(
                    observed_condition=(
                        "shared host stop marked before the sandbox child was submitted"
                    )
                )
            pass_fds = (
                *(() if process_home_lease is None else process_home_lease.pass_fds),
                *(
                    ()
                    if self._filesystem_launch_lease is None
                    else self._filesystem_launch_lease.pass_fds
                ),
            )
            spare = self._bind_spare(cmd, env, process_home_lease)
            if spare is not None:
                receiver.close()
                receiver = spare.channel
                self._bootstrap = spare.process
            else:
                self._bootstrap = await ManagedProcess.spawn_bootstrap(
                    cmd
                    if process_home_lease is None
                    else process_home_lease.wrap(
                        cmd, credential=NamespaceCredential.ELEVATED
                    ),
                    view_export=sender,
                    cwd=str(self._workdir),
                    env=env,
                    # Its own session keeps a process-group-wide signal aimed
                    # at the broker (or anything else sharing the broker's
                    # group) from also reaching this subprocess; it also lets
                    # kill_process()'s own process-group signal reap this
                    # subprocess's own descendants.
                    registry=process_registry,
                    pass_fds=pass_fds,
                )
            sender.close()
            receiver.setblocking(False)
            with anyio.fail_after(
                self._silence_timeout if self._silence_timeout > 0 else None
            ):
                await self._bootstrap_view_or_exit(receiver, self._bootstrap)
                try:
                    observation = receive_bootstrap_view(
                        receiver, process=self._bootstrap
                    )
                except ConnectionResetError as error:
                    raise await self._bootstrap_exit_error(self._bootstrap) from error
            if spare is not None and not seatbelt_confines(self._bootstrap.pid):
                # The spare exports its view only after confining itself; one
                # that did not is never given the Task.
                observation.close()
                raise SandboxCrashError(
                    "A bound spare sandbox is not confined by its Seatbelt "
                    f"profile task_id={self._runtime_identity!r}"
                )
            self._bootstrap_view = observation
            intents = self._visible_source_intents(observation)
            ownership = self._filesystem_ownership
            birth_intents: tuple[FilesystemBindIntent, ...] = ()
            if self._constructor_private_tmp():
                identity = FilesystemIdentity(
                    instance_id=sources.instance_id,
                    namespace=FilesystemNamespace.TASK,
                    owner_context_id=self._context_id,
                    path=SANDBOX_TEMPORARY_DIRECTORY,
                )
                private_tmp = pin_constructor_private_tmp(observation, identity)
                birth_intents = (private_tmp,)
                self._filesystem_anchors.append(private_tmp.backing)
                intents = (*intents, private_tmp)
                ownership = (
                    *ownership,
                    PermissionRequirement(
                        object=FilesystemPermissionObject(
                            **identity.model_dump(),
                            extent=FilesystemObjectExtent.DIRECTORY,
                        ),
                        level=PermissionLevel.READ_WRITE,
                    ),
                )
            view = await to_thread.run_sync(
                partial(
                    HeldFilesystemView,
                    observation,
                    intents,
                    tuple(dict.fromkeys(ownership)),
                    origin_intents=(*self._filesystem_intents, *birth_intents),
                    profile=self._sandbox_profile,
                )
            )
            try:
                if self._run_id is None and isinstance(
                    observation.platform_view, LinuxNamespaceView
                ):
                    # A native CodeRun reads its directories through this
                    # namespace; the source is sealed before ACK and held
                    # for each CodeRun from its start to its end.
                    await to_thread.run_sync(
                        partial(
                            view.seal_code_run_sources,
                            owner_loop=asyncio.get_running_loop(),
                            context_id=self._context_id,
                            namespace_owner=process_home_lease,
                        )
                    )
                if self._run_id is not None:
                    await to_thread.run_sync(
                        partial(
                            view.seal_source_owner,
                            owner_loop=asyncio.get_running_loop(),
                            context_id=self._context_id,
                            run_id=self._run_id,
                            namespace_owner=process_home_lease,
                        )
                    )
                acknowledge_bootstrap_view(receiver, observation)
                if self._filesystem_views is not None and self._run_id is not None:
                    try:
                        self._filesystem_views.publish(
                            sources.instance_id,
                            self._context_id,
                            self._run_id,
                            view,
                            self._execution_context_builder,
                        )
                    except PermissionError:
                        if process_identity_still_alive(observation.spawn):
                            raise
                        # The spawn ended after its acknowledged export. Its
                        # view is never published; the handshake's exit watcher
                        # reports the boot exit like any exit before CONNECTED.
                        await view.aclose()
                        return self._bootstrap
            except BaseException:
                await view.aclose()
                raise
            self._filesystem_view = view
        finally:
            sender.close()
            receiver.close()
        return self._bootstrap

    async def _await_boot_connected(
        self,
        connection_task: asyncio.Task[_SandboxBootPayload],
        exit_task: asyncio.Task[int | None],
        boot_deadline: float | None,
    ) -> tuple[_SandboxBootPayload, float]:
        connection_wait_started_at = time.monotonic()
        done, pending, stop_won = await self._wait_boot_or_host_stop(
            [connection_task, exit_task],
            boot_deadline,
        )
        connected_wait_ms = (time.monotonic() - connection_wait_started_at) * 1000.0
        self._boot_connected_wait_ms = connected_wait_ms
        if exit_task not in done and connection_task not in done and stop_won:
            # The stop won before CONNECTED. This is not a transport timeout,
            # and the owner close reaps the child the boot already spawned.
            self._cancel_unfinished_boot(
                observed_condition=("shared host stop marked before ROUTER CONNECTED")
            )
        if not done:
            stderr_snippet = await self._stop_stderr_logger_and_read()
            self._boot_handshake_status = SandboxHandshakeStatus.TIMED_OUT
            self._record_boot_error(
                code=SandboxBootErrorCode.CONNECTION_TIMED_OUT,
                reason=(
                    f"sandbox transport connection timed out after "
                    f"{self._silence_timeout}s"
                ),
                observed_condition=(
                    "transport deadline expired before ROUTER CONNECTED "
                    "while child remained alive"
                ),
                bounded_stderr=stderr_snippet or None,
            )
            raise SandboxCrashError(
                f"Sandbox transport connection timed out after "
                f"{self._silence_timeout}s\n"
                f"stderr: {stderr_snippet or '(empty)'}",
            )
        if exit_task in done:
            returncode = exit_task.result()
            stderr_snippet = await self._stop_stderr_logger_and_read()
            self._boot_handshake_status = (
                SandboxHandshakeStatus.EXITED_BEFORE_CONNECTION
            )
            self._record_boot_error(
                code=SandboxBootErrorCode.EXITED_BEFORE_CONNECTION,
                reason=f"Sandbox subprocess exited before CONNECTED with rc={returncode}",
                observed_condition="child process exited before ROUTER CONNECTED",
                bounded_stderr=stderr_snippet or None,
                child_returncode=returncode,
            )
            if returncode == RUNTIME_UNIMPORTABLE_EXIT_CODE:
                raise TaskEnvironmentUnavailable(
                    "the sandbox runtime could not import its bootstrap; "
                    f"stderr: {stderr_snippet or '(empty)'}"
                )
            raise SandboxCrashError(
                f"Sandbox subprocess exited before ZMQ handshake (rc={returncode})\n"
                f"stderr: {stderr_snippet or '(empty)'}",
                returncode=returncode,
            )
        for task in pending:
            if task is not exit_task:
                task.cancel()
        await asyncio.gather(
            *(task for task in pending if task is not exit_task),
            return_exceptions=True,
        )
        connection_payload_raw = connection_task.result()
        connection_payload = (
            connection_payload_raw if isinstance(connection_payload_raw, dict) else {}
        )
        self._lifecycle.receive_connected()
        logger.debug(
            f"[sandbox] transport connected task_id={self._runtime_identity} pid={self.pid}; "
            "awaiting runtime readiness"
        )
        return connection_payload, connected_wait_ms

    async def _await_boot_ready(
        self,
        ready_task: asyncio.Task[_SandboxBootPayload],
        exit_task: asyncio.Task[int | None],
        boot_deadline: float | None,
    ) -> _SandboxBootPayload:
        ready_wait_started_at = time.monotonic()
        ready_done, ready_pending, stop_won = await self._wait_boot_or_host_stop(
            [ready_task, exit_task],
            boot_deadline,
        )
        self._boot_ready_wait_ms = (time.monotonic() - ready_wait_started_at) * 1000.0
        if exit_task not in ready_done and ready_task not in ready_done and stop_won:
            self._cancel_unfinished_boot(
                observed_condition=(
                    "shared host stop marked after ROUTER CONNECTED "
                    "and before sandbox_ready"
                )
            )
        if not ready_done:
            stderr_snippet = await self._stop_stderr_logger_and_read()
            self._boot_handshake_status = SandboxHandshakeStatus.TIMED_OUT
            self._record_boot_error(
                code=SandboxBootErrorCode.READY_TIMED_OUT,
                reason=(
                    f"sandbox runtime readiness timed out after "
                    f"{self._silence_timeout}s"
                ),
                observed_condition=(
                    "ROUTER CONNECTED was received but sandbox_ready was not "
                    "received before the shared boot deadline while child "
                    "remained alive"
                ),
                bounded_stderr=stderr_snippet or None,
            )
            raise SandboxCrashError(
                f"Sandbox runtime readiness timed out after "
                f"{self._silence_timeout}s\n"
                f"stderr: {stderr_snippet or '(empty)'}",
            )
        if exit_task in ready_done:
            returncode = exit_task.result()
            stderr_snippet = await self._stop_stderr_logger_and_read()
            self._boot_handshake_status = SandboxHandshakeStatus.EXITED_BEFORE_READY
            self._record_boot_error(
                code=SandboxBootErrorCode.EXITED_BEFORE_READY,
                reason=(
                    "Sandbox subprocess exited after CONNECTED but before "
                    f"sandbox_ready with rc={returncode}"
                ),
                observed_condition=(
                    "ROUTER CONNECTED was received before child process exit, "
                    "but sandbox_ready was not received"
                ),
                bounded_stderr=stderr_snippet or None,
                child_returncode=returncode,
            )
            raise SandboxCrashError(
                "Sandbox subprocess exited before runtime readiness "
                f"(rc={returncode})\n"
                f"stderr: {stderr_snippet or '(empty)'}",
                returncode=returncode,
            )
        for task in ready_pending:
            task.cancel()
        await asyncio.gather(*ready_pending, return_exceptions=True)
        ready_payload_raw = ready_task.result()
        ready_payload = ready_payload_raw if isinstance(ready_payload_raw, dict) else {}
        return ready_payload

    def _finish_boot(
        self,
        *,
        connection_payload: _SandboxBootPayload,
        ready_payload: _SandboxBootPayload,
        spawn_ms: float,
        connected_wait_ms: float,
        boot_started_at_ns: int,
    ) -> None:
        self._record_landlock_outcome(ready_payload)
        self._handshake_tasks = ()
        self._boot_handshake_status = SandboxHandshakeStatus.CONNECTED
        self._write_boot_state()
        logger.debug(f"[sandbox] ready task_id={self._runtime_identity} pid={self.pid}")
        # A context of its own, for the reason stated at the stderr logger:
        # inheriting the starting Step's would report that Step's identity
        # for every later exit.
        self._exit_watcher_task = asyncio.get_running_loop().create_task(
            self._exit_watcher(),
            name="sandbox-exit-watcher",
            context=contextvars.Context(),
        )
        self._expected_process_exit_reason = None
        self._startup_profile = SandboxStartProfile(
            bootstrap_entry_ms=float(connection_payload.get("bootstrap_entry_ms", 0.0)),
            pre_main_ms=float(connection_payload.get("pre_main_ms", 0.0)),
            module_import_ms=float(connection_payload.get("module_import_ms", 0.0)),
            zmq_init_ms=float(connection_payload.get("zmq_init_ms", 0.0)),
            dealer_connect_ms=float(connection_payload.get("dealer_connect_ms", 0.0)),
            connected_send_ms=float(connection_payload.get("connected_send_ms", 0.0)),
            ready_send_ms=float(ready_payload.get("ready_send_ms", 0.0)),
            spawn_ms=spawn_ms,
            connected_wait_ms=connected_wait_ms,
            ready_wait_ms=self._boot_ready_wait_ms,
        )
        self._emit_boot_span(boot_started_at_ns)
        self._cleanup_patch_config_file()

    async def _handle_boot_failure(
        self,
        exc: BaseException,
        *,
        spawn_attempted: bool,
        boot_started_at_ns: int,
    ) -> None:
        if self._boot_error is None:
            if isinstance(exc, asyncio.CancelledError):
                self._boot_handshake_status = SandboxHandshakeStatus.CANCELLED
                error_code = SandboxBootErrorCode.BOOT_CANCELLED
                observed = "sandbox boot owner was cancelled"
            elif self._boot_spawn_status is SandboxSpawnStatus.NOT_STARTED:
                self._boot_spawn_status = SandboxSpawnStatus.FAILED
                if spawn_attempted:
                    error_code = SandboxBootErrorCode.SPAWN_FAILED
                    observed = "sandbox child spawn failed"
                else:
                    error_code = SandboxBootErrorCode.RENDER_FAILED
                    observed = "sandbox request rendering failed before spawn"
            else:
                self._boot_handshake_status = SandboxHandshakeStatus.FAILED
                error_code = SandboxBootErrorCode.RENDER_FAILED
                observed = "sandbox boot failed before ROUTER CONNECTED"
            self._record_boot_error(
                code=error_code,
                reason=str(exc),
                observed_condition=observed,
            )
        if self._lifecycle.state not in {
            SandboxProcessState.FAILED,
            SandboxProcessState.CLOSING,
            SandboxProcessState.CLOSED,
        }:
            self._lifecycle.fail()
        try:
            await self.aclose()
        except BaseException as cleanup_exc:
            self._boot_cleanup_status = SandboxCleanupStatus.FAILED
            if self._boot_error is not None:
                self._boot_error = self._boot_error.model_copy(
                    update={"cleanup_failure": str(cleanup_exc)}
                )
            self._write_boot_state()
            logger.exception(
                "[sandbox] cleanup failed after boot failure "
                f"task_id={self._runtime_identity}: {cleanup_exc}"
            )
        self._emit_boot_span(boot_started_at_ns)

    async def _stop_stderr_logger_and_read(self) -> str:
        if self._stderr_logger_task is not None:
            self._stderr_logger_task.cancel()
            await asyncio.gather(self._stderr_logger_task, return_exceptions=True)
            self._stderr_logger_task = None
        return await self._read_stderr_snippet()

    def kill_process(self, *, reason: str | None = None) -> None:
        """Kill the sandbox subprocess immediately (synchronous, safe to call anywhere).

        Called from exec_step() on CancelledError to prevent orphan subprocesses
        when asyncio.wait_for() cancels the coroutine while user code is executing.
        aclose() will later reap the process and release ZMQ sockets.
        """
        if self._bootstrap is not None and self._bootstrap.is_alive:
            self._expected_process_exit_reason = reason
            self._bootstrap.kill()

    def abandon_step_for_suspended_authorization(self) -> None:
        """End the in-flight Step without delivering a syscall result.

        Host stop suspended an authorization wait. The operation stays at its
        recorded phase. A syscall result would finish that call, so the Step
        observes a sandbox stop instead and the Host can release it.
        """

        pending = self._pending_exec
        if pending is not None and not pending.done():
            pending.set_exception(
                SandboxCrashError(
                    "SandboxProcess: host stop suspended an authorization wait; "
                    f"task_id={self._runtime_identity!r}"
                )
            )
        self.kill_process(reason="authorization_wait_suspended")

    def abort_current_step(self, error: SyscallHandlerStepAbort) -> None:
        """End the in-flight Step with `error` and stop the subprocess.

        The exception is installed before the kill so the subsequent process
        teardown, which only fails a pending exec that is still undecided,
        cannot replace `error` with a generic crash.
        """
        pending = self._pending_exec
        if pending is not None and not pending.done():
            pending.set_exception(error)
        self.kill_process(reason="step_aborted_by_syscall_handler")

    async def aclose(self) -> None:
        """Terminate the sandbox subprocess and release all resources.

        Must be awaited while the event loop is still running so that
        ``proc.wait()`` can drain the asyncio subprocess transport cleanly.
        Skipping the await causes ``BaseSubprocessTransport.__del__`` to fire
        after loop closure, raising ``RuntimeError: Event loop is closed``.

        Shielded from cancellation so that proc.kill() always executes even
        when the caller is cancelled (e.g. asyncio.wait_for timeout). The shield
        is why the scope carries its own deadline: a caller cannot supply one
        through it, and its immediate caller (PythonRuntimeActor teardown) is
        shielded too.
        """
        logger.debug(
            f"[sandbox] aclose task_id={self._runtime_identity} pid={self.pid}",
        )
        with anyio.move_on_after(
            SANDBOX_CLOSE_BUDGET_SECONDS, shield=True
        ) as close_scope:
            await self._close_once()
        if self._boot_spawn_status is SandboxSpawnStatus.NOT_STARTED:
            # Nothing was booted, so there is no boot to report on. Writing one
            # would put a boot record on disk for a child that never existed.
            return
        if (
            not close_scope.cancelled_caught
            and self._lifecycle.state is SandboxProcessState.CLOSED
            and self._allocation_domain_retired
        ):
            self._boot_cleanup_status = SandboxCleanupStatus.SUCCEEDED
            self._write_boot_state()
            return
        self._boot_cleanup_status = SandboxCleanupStatus.FAILED
        self._write_boot_state()
        if self._bootstrap is not None and self._bootstrap.is_alive:
            logger.error(
                "process.py:SandboxProcess.aclose: child exit remains unconfirmed; "
                f"task_id={self._runtime_identity!r} pid={self.pid!r}"
            )
            return
        if not self._allocation_domain_retired:
            logger.error(
                "process.py:SandboxProcess.aclose: allocation domain release remains "
                f"unconfirmed; task_id={self._runtime_identity!r} "
                f"directory={self._namespace_ipc_store.journal_directory!s}"
            )
            return
        logger.error(
            "process.py:SandboxProcess.aclose: owned resource release remains "
            "unfinished "
            f"task_id={self._runtime_identity!r} pid={self.pid!r} "
            f"budget={SANDBOX_CLOSE_BUDGET_SECONDS}s "
            f"lifecycle_state={self._lifecycle.state.value!r}"
        )

    async def _close_once(self) -> None:
        """Run the cleanup, or wait for the close that is already running it."""
        if self._closing:
            await self._close_finished.wait()
            return
        self._closing = True
        try:
            await self._cleanup_owned_resources()
        except BaseException:
            if self._lifecycle.state is SandboxProcessState.CLOSING:
                self._lifecycle.fail()
            self._boot_cleanup_status = SandboxCleanupStatus.FAILED
            self._write_boot_state()
            raise
        finally:
            self._close_finished.set()

    async def _cleanup_owned_resources(self) -> None:
        if self._lifecycle.state is SandboxProcessState.CLOSED:
            return
        self._lifecycle.close()
        if self._lifecycle.state is SandboxProcessState.CLOSED:
            self._allocation_domain_retired = self._namespace_ipc_store.retire()
            return

        bg_tasks, syscall_tasks = self._close_background_work()
        returncode: int | None = None
        dependencies_released = False
        try:
            returncode = await self._close_subprocess()
            if self._bootstrap is None or not self._bootstrap.is_alive:
                if self._filesystem_view is not None:
                    if (
                        self._filesystem_views is not None
                        and self._filesystem_sources is not None
                        and self._run_id is not None
                    ):
                        self._filesystem_views.withdraw(
                            self._filesystem_sources.instance_id,
                            self._context_id,
                            self._run_id,
                            self._filesystem_view,
                        )
                    await self._filesystem_view.aclose()
                    self._filesystem_view = None
                    if self._filesystem_views is not None:
                        await self._filesystem_views.settle_sources(self._context_id)
                if self._bootstrap_view is not None:
                    closing_view = self._bootstrap_view
                    disposal = asyncio.get_running_loop().run_in_executor(
                        None, closing_view.close
                    )
                    try:
                        await asyncio.shield(disposal)
                    except asyncio.CancelledError:
                        await asyncio.shield(disposal)
                        raise
                    self._bootstrap_view = None
                anchors = tuple(self._filesystem_anchors)

                def close_anchors() -> None:
                    with ExitStack() as release:
                        for anchor in anchors:
                            release.callback(anchor.close)

                disposal = asyncio.get_running_loop().run_in_executor(
                    None, close_anchors
                )
                try:
                    await asyncio.shield(disposal)
                except asyncio.CancelledError:
                    await asyncio.shield(disposal)
                    raise
                self._filesystem_anchors.clear()
                self._filesystem_intents = ()
                self._native_filesystem_bindings = ()
                self._filesystem_denial_masks = ()
                if self._filesystem_launch_lease is not None:
                    self._filesystem_launch_lease.close()
                    self._filesystem_launch_lease = None
                await self._release_process_home()
                await self._close_egress_server()
                dependencies_released = True
            # Last, and the only step here that waits on work this process does
            # not itself end: a cancelled task settles on its own schedule.
            await self._await_task_groups(bg_tasks, syscall_tasks)
        finally:
            self._finish_close(
                returncode,
                dependencies_released=dependencies_released,
                producers_stopped=all(
                    task.done() for task in (*bg_tasks, *syscall_tasks)
                ),
            )

    def _finish_close(
        self,
        returncode: int | None,
        *,
        dependencies_released: bool,
        producers_stopped: bool,
    ) -> None:
        """Record the terminal facts of a close, whatever else got that far.

        Synchronous by construction: these must hold even when the close budget
        expired. Unconfirmed child or dependency release remains a failed
        lifecycle; only confirmed release permits a fresh sandbox to start.
        """
        self._unregister_hub()
        self._settle_pending_futures(
            returncode=returncode,
            stderr_snippet="",
        )
        child_exited = self._bootstrap is None or not self._bootstrap.is_alive
        if child_exited:
            self._cleanup_patch_config_file()
            if producers_stopped:
                self._allocation_domain_retired = self._namespace_ipc_store.retire()
        if self._lifecycle.state is SandboxProcessState.CLOSING:
            if (
                child_exited
                and dependencies_released
                and self._allocation_domain_retired
            ):
                self._lifecycle.cleanup_complete()
            else:
                self._lifecycle.fail()

    async def _close_egress_server(self) -> None:
        egress_server = self._egress_server
        if egress_server is None:
            return
        self._egress_server = None
        await egress_server.close()

    def _close_background_work(
        self,
    ) -> tuple[list[asyncio.Task[Any]], list[asyncio.Task[Any]]]:
        bg_tasks = [
            t
            for t in (
                self._stderr_logger_task,
                self._exit_watcher_task,
                *self._handshake_tasks,
            )
            if t is not None
        ]
        self._stderr_logger_task = None
        self._exit_watcher_task = None
        self._handshake_tasks = ()
        for task in bg_tasks:
            task.cancel()

        syscall_tasks = list(self._syscall_tasks)
        for task in syscall_tasks:
            task.cancel()
        self._pending_operation_ids.clear()
        self._execution_sequence_tasks.clear()
        return bg_tasks, syscall_tasks

    async def _close_subprocess(self) -> int | None:
        if self._bootstrap is None:
            return None
        return await self._bootstrap.hard_kill(
            wait_timeout=SANDBOX_SUBPROCESS_REAP_BUDGET_SECONDS
        )

    async def _await_task_groups(
        self,
        bg_tasks: list[asyncio.Task[Any]],
        syscall_tasks: list[asyncio.Task[Any]],
    ) -> None:
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        if not syscall_tasks:
            return
        await asyncio.gather(*syscall_tasks, return_exceptions=True)
        self._syscall_tasks.difference_update(syscall_tasks)

    def _unregister_hub(self) -> None:
        if self._runtime_identity:
            self._hub.unregister(self._runtime_identity)

    def _cleanup_patch_config_file(self) -> None:
        patch_config_path = self._patch_config_path
        self._patch_config_path = None
        if patch_config_path is None:
            return
        try:
            patch_config_path.unlink()
        except FileNotFoundError:
            return

    def _settle_pending_futures(
        self,
        *,
        returncode: int | None,
        stderr_snippet: str,
    ) -> None:
        pending_keys = list(self._pending_responses.keys())
        log_message = (
            f"[sandbox] aclose with pending futures task_id={self._runtime_identity} "
            f"rc={returncode} pending={pending_keys} stderr={stderr_snippet or '(empty)'}"
        )
        if pending_keys:
            logger.error(log_message)
        else:
            logger.debug(log_message)
        crash = SandboxCrashError(
            f"Sandbox subprocess stopped (rc={returncode}, pending={pending_keys})\nstderr: {stderr_snippet or '(empty)'}",
            returncode=returncode,
        )
        for fut in list(self._pending_responses.values()):
            if not fut.done():
                fut.set_exception(crash)
        self._pending_responses.clear()
        if self._pending_exec is not None and not self._pending_exec.done():
            self._pending_exec.set_exception(crash)
        self._pending_exec = None
        self.fail_running_code(crash)

    @property
    def pid(self) -> int | None:
        """Return the sandbox subprocess PID, or None if not yet started or already stopped."""
        if self._bootstrap is None:
            return None
        return self._bootstrap.pid

    # ── exec_step / exec_block ─────────────────────────────────────────────────

    async def exec_step(
        self,
        *,
        step_id: StepId,
        step_index: StepSeq,
        canonical_code: str,
        first_operation_ordinal: int,
        deadline_at: OccurredAt,
        kill_at: OccurredAt,
    ) -> SandboxStepOutcome:
        """Run one Agent-authored Step body, and hold it to a Step's own rules.

        A thin wrapper over `exec_block` and deliberately not a rename of it:
        a Step is not a block with a label, it is the one submission the
        return-block condition governs, and a caller has to ask for that by calling this
        operation rather than by setting a flag on the primitive.
        """
        return await self.exec_block(
            submission=SandboxSubmission(
                kind=SandboxSubmissionKind.AGENT_STEP,
                token=SubmissionToken(str(step_id)),
                ordinal=int(step_index),
            ),
            canonical_code=canonical_code,
            first_operation_ordinal=first_operation_ordinal,
            deadline_at=deadline_at,
            kill_at=kill_at,
        )

    async def exec_block(
        self,
        *,
        submission: SandboxSubmission,
        canonical_code: str,
        first_operation_ordinal: int,
        deadline_at: OccurredAt,
        kill_at: OccurredAt,
        code_preparation: CodeRuntimePreparation | None = None,
    ) -> SandboxStepOutcome:
        """Run one canonical block: dispatch its syscalls, bound it, report it.

        `deadline_at` is when the sandbox stops the block's code by raising
        into it. `kill_at` is when this process stops waiting for the block's
        result and kills the subprocess: the bound for code that could not be
        stopped.

        The primitive under every sandbox execution. It carries a submission
        identity and no Step vocabulary, and it applies no structural condition
        to the block it runs -- a check script and a Code Resource program
        reach the sandbox through here and are not Step bodies.
        """
        managed_code = submission.kind is SandboxSubmissionKind.CODE_RESOURCE
        if managed_code != (code_preparation is not None):
            raise ValueError("Managed Code submissions require their own inputs")
        logger.debug(
            f"[sandbox.exec_block] kind={submission.kind.value} "
            f"submission_token={submission.token} ordinal={submission.ordinal} "
            f"code_len={len(canonical_code)}"
        )
        async with self._exec_lock:
            spool_dir = step_output_root(self._runtime_artifacts_root)
            make_directories(spool_dir)
            spool_name = hashlib.sha256(
                str(submission.token).encode("utf-8")
            ).hexdigest()
            spool_path = spool_dir / f"{spool_name}.txt"
            spool_path.write_text("", encoding="utf-8")
            prepare_ordinary_peer_ipc(spool_path)
            # The spool is private runtime transport, not Agent workspace data.
            # The child resolves this relative path against its runtime-artifact
            # root carried by the bootstrap patch.
            relative_spool = spool_path.relative_to(self._runtime_artifacts_root)
            loop = asyncio.get_running_loop()
            pending_exec: asyncio.Future[SandboxStepOutcome] = loop.create_future()
            self._pending_exec = pending_exec
            self._exec_submission = submission
            try:
                # The block's result is awaited until the kill bound: a block
                # stopped at its deadline reports after it.
                self._exec_deadline_at = float(kill_at)
                self._execution_sequence_tasks.clear()

                # W3C traceparent for the host span dispatching this step, so sandbox
                # syscalls emitted while executing it can be re-parented under the same
                # trace on the way back (process_ipc.handle_syscall). It is retained
                # because the exec_result arrives on the hub reader task, which does not
                # inherit this step's span context (process_ipc.deserialize_result).
                self._exec_trace_context = inject_trace_context()
                # Retained for the same reason as the traceparent above: the
                # exec_result arrives on the hub reader task, which holds neither
                # this Step's span context nor the code it dispatched. REJECTION-
                # CONTRACT-004's reference set is derived from that code where the
                # failure is turned into a StepError (process_ipc.deserialize_result).
                self._exec_canonical_code = canonical_code
                remaining = max(0.0, float(kill_at) - time.time())
                with anyio.fail_after(remaining):
                    if code_preparation is not None:
                        await self._prepare_code_runtime(code_preparation)
                    await self._send(
                        {
                            "type": "exec",
                            # The submission's own identity. `submission_kind`
                            # is what the sandbox reads to know whether the
                            # block it is about to parse is a Step body; the
                            # host knew by virtue of which operation was
                            # called, and this is what stops that knowledge
                            # being dropped at the process boundary.
                            "submission_token": str(submission.token),
                            "submission_kind": submission.kind.value,
                            "seq": submission.ordinal,
                            "code": canonical_code,
                            "first_operation_ordinal": first_operation_ordinal,
                            "deadline_at": float(deadline_at),
                            "kill_at": float(kill_at),
                            "task_id": self._runtime_identity,
                            "trace_context": self._exec_trace_context,
                            "text_output_spool": str(relative_spool),
                        },
                        deadline=LocalDeadline(anyio.current_time() + remaining),
                    )
                    logger.debug(
                        f"[sandbox.exec_block] submission_token={submission.token} sent, awaiting result..."
                    )
                    result = await pending_exec
                    if (
                        managed_code
                        and result.captured_file_writes
                        and self._on_syscall is not None
                    ):
                        # Legacy Step exit records its own trailing captures.
                        # A CodeRun has only its committed claim and outcome.
                        await self._on_syscall.record_resolved_writes(
                            step_id=StepId(str(submission.token)),
                            deadline_at=kill_at,
                            writes=result.captured_file_writes,
                        )
            except TimeoutError as error:
                self.kill_process(reason="exec_step_deadline_expired")
                raise SandboxExecDeadlineExceeded(
                    "SandboxProcess.exec_block: the block's code did not end "
                    "before its kill bound; "
                    f"task_id={self._runtime_identity!r} "
                    f"submission_token={submission.token!r} "
                    f"deadline_at={deadline_at!r} kill_at={kill_at!r}",
                    text_output=spool_path.read_text(encoding="utf-8"),
                ) from error
            except SandboxCrashError as error:
                cpu_ceiling_reason = _cpu_ceiling_crash_reason(
                    returncode=error.returncode,
                    ceilings=self._compute_ceilings,
                    task_id=self._runtime_identity,
                    submission_token=submission.token,
                    step_timeout=self._config.step_timeout,
                )
                crash = (
                    SandboxCrashError
                    if cpu_ceiling_reason is None
                    else SandboxComputeCeilingExceeded
                )
                raise crash(
                    cpu_ceiling_reason
                    if cpu_ceiling_reason is not None
                    else str(error),
                    returncode=error.returncode,
                    signal=error.signal,
                    text_output=spool_path.read_text(encoding="utf-8"),
                ) from error
            except asyncio.CancelledError:
                logger.warning(
                    f"[sandbox.exec_block] submission_token={submission.token} cancelled — killing subprocess task_id={self._runtime_identity}"
                )
                self.kill_process(reason="exec_step_cancelled")
                raise
            finally:
                if self._pending_exec is pending_exec:
                    self._pending_exec = None
                self._exec_submission = None
                _release_response_future(pending_exec)
                spool_path.unlink(missing_ok=True)
            attributed_result = _attribute_address_space_ceiling(
                result,
                ceilings=self._compute_ceilings,
                task_id=self._runtime_identity,
                submission_token=submission.token,
            )
            _log_exec_result(submission.token, attributed_result)
            return attributed_result

    async def run_code(
        self,
        *,
        submission: SandboxSubmission,
        canonical_code: str,
        code_preparation: CodeRuntimePreparation,
        context: CodeRunContextBinding,
        file_limit: CodeRunFileLimit | None = None,
    ) -> SandboxCodeRunResult:
        """Start one CodeRun beside any already running and await its end.

        `context` travels with the CodeRun's preparation and becomes `me`.
        `file_limit` holds its file functions below what this process may do.

        No deadline bounds it: it ends when its code ends or when
        `cancel_code` cancels it. A dead process ends it with
        `SandboxCrashError`.
        """

        if submission.kind is not SandboxSubmissionKind.CODE_RESOURCE:
            raise ValueError("run_code runs Code Resource submissions only")
        token = str(submission.token)
        if token in self._code_run_futures:
            raise ValueError(f"CodeRun is already running: {token!r}")
        future: asyncio.Future[SandboxCodeRunResult] = (
            asyncio.get_running_loop().create_future()
        )
        preparation_uid = self._namespace_ipc_store.put(
            dump_namespace({"preparation": code_preparation, "context": context})
        )
        self._code_run_submissions[token] = submission
        self._code_run_futures[token] = future
        self._code_run_syscalls[token] = set()
        self._code_run_ends[token] = anyio.Event()
        try:
            await self._send(
                deadline=self._control_send_deadline(),
                msg={
                    "type": CODE_RUN_START,
                    "submission_token": token,
                    "code": canonical_code,
                    "preparation_shm_uid": preparation_uid,
                    "trace_context": inject_trace_context(),
                    "file_limit": None
                    if file_limit is None
                    else {
                        **file_boundary_config(file_limit.profile),
                        "reason": file_limit.reason,
                    },
                },
            )
            result = await asyncio.shield(future)
            if result.file_writes and self._on_syscall is not None:
                await self._on_syscall.record_resolved_writes(
                    step_id=StepId(token),
                    deadline_at=None,
                    writes=result.file_writes,
                )
            abort = self._code_run_aborts.get(token)
            if abort is not None:
                return replace(result, exit=CodeRunExit.FAILED, detail=str(abort))
            return result
        finally:
            self._code_run_aborts.pop(token, None)
            self._code_run_submissions.pop(token, None)
            self._code_run_futures.pop(token, None)
            self._code_run_syscalls.pop(token, None)
            self._code_run_ends.pop(token, None)
            self._namespace_ipc_store.delete(preparation_uid)

    async def abort_code(self, token: str, error: SyscallHandlerStepAbort) -> None:
        """End the CodeRun whose call ended it, as a failure of that code alone."""

        self._code_run_aborts[token] = error
        await self.cancel_code(token)

    async def cancel_code(self, token: str) -> None:
        """Raise CancelledError inside one running CodeRun only."""

        if token in self._code_run_futures:
            await self._send(
                {"type": CODE_RUN_CANCEL, "submission_token": token},
                deadline=self._control_send_deadline(),
            )

    def _control_send_deadline(self) -> LocalDeadline:
        return LocalDeadline(anyio.current_time() + _CODE_RUN_SEND_SECONDS)

    @contextmanager
    def code_run_source(self, code_run_id: CodeRunId) -> Iterator[None]:
        """Hold this process's constructor source for one CodeRun, start to end.

        Only a Linux namespace view has one; elsewhere a retained directory
        reads its Host pathname and nothing is held.
        """
        view = self._filesystem_view
        sources = None if view is None else view.code_run_sources
        if sources is None:
            yield
            return
        with sources.held_for(code_run_id):
            yield

    def code_run_positions(self) -> dict[str, CodeRunStopPoint]:
        """Where each running CodeRun was at the monitor's last record."""

        return read_code_run_positions(Path(self._runtime_artifacts_root))

    def fail_running_code(self, crash: BaseException) -> None:
        for future in tuple(self._code_run_futures.values()):
            if not future.done():
                future.set_exception(crash)

    async def _send_and_wait(
        self, prefix: str, msg: dict[str, Any], timeout_s: float | None = None
    ) -> dict[
        str, Any
    ]:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        """Send a sequenced command and wait for its reply while the sandbox lives.

        Silence is not death. The exit watcher already fails every pending
        response the moment the child exits, so a bound that expired and
        concluded death could only ever have expired on a running subprocess:
        it could not detect a death, only manufacture one. What the sandbox is
        doing during that silence is dispatching this very command inline on
        its ZMQ reader loop, at a cost that scales with what the Agent
        accumulated -- a quantity no configured figure bounds.

        So the bound is an interval of tolerated silence, and reaching it asks
        rather than concludes: an exited child is dead, a child whose peer
        libzmq no longer routes to is unreachable, and a child that is running
        and addressable is working. Only the caller's own budget ends the wait
        for the third.
        """
        silence_interval_s = (
            timeout_s
            if timeout_s is not None and timeout_s > 0
            else self._silence_timeout
        )
        seq_key = f"{prefix}_{next(self._seq_counter)}"
        fut: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        self._pending_responses[seq_key] = fut
        silent_since = anyio.current_time()
        try:
            await self._send(
                {**msg, "_seq": seq_key},
                deadline=create_local_deadline(silence_interval_s),
            )
            while True:
                with anyio.move_on_after(silence_interval_s):
                    return await asyncio.shield(fut)
                self._require_sandbox_reachable(
                    prefix=prefix,
                    silent_for_s=anyio.current_time() - silent_since,
                )
        finally:
            if self._pending_responses.get(seq_key) is fut:
                self._pending_responses.pop(seq_key)
            _release_response_future(fut)

    def _require_sandbox_reachable(self, *, prefix: str, silent_for_s: float) -> None:
        """Raise unless the silent sandbox is still running and still routable.

        Returning is the statement that waiting longer is the right thing to
        do. The kill below is the only one on this path, and it follows a
        transport that reported the peer gone rather than a clock that ran out.
        """
        bootstrap = self._bootstrap
        if bootstrap is None or not bootstrap.is_alive:
            returncode = None if bootstrap is None else bootstrap.returncode
            raise SandboxCrashError(
                f"SandboxProcess._send_and_wait: operation={prefix!r} "
                f"task_id={self._runtime_identity!r} the sandbox subprocess exited while "
                f"the command was pending; returncode={returncode!r} "
                f"expected_exit_reason={self._expected_process_exit_reason!r} "
                f"silent_for={silent_for_s:.1f}s",
                returncode=returncode,
            )
        try:
            self._hub.probe_peer_addressable(self._runtime_identity)
        except ZMQPeerUnreachable as unreachable:
            self.kill_process(reason=f"{prefix}_peer_unreachable")
            raise SandboxCrashError(
                f"SandboxProcess._send_and_wait: operation={prefix!r} "
                f"task_id={self._runtime_identity!r} the sandbox subprocess is running "
                f"but its command channel no longer reaches it; pid={self.pid!r} "
                f"silent_for={silent_for_s:.1f}s reason={unreachable}"
            ) from unreachable
        logger.debug(
            f"[sandbox] operation={prefix!r} task_id={self._runtime_identity!r} is still "
            f"working: pid={self.pid!r} silent_for={silent_for_s:.1f}s"
        )

    async def load_tools(
        self,
        tools_spec: list[
            dict[str, Any]
        ],  # Type-boundary rationale: tool spec/object from runtime plugin; schema defined by each plugin
    ) -> None:  # Type-boundary rationale: tool specification dicts from external JSON tool-use bridge.
        """Send importlib-based tool specs to the subprocess for injection."""
        msg = await self._send_and_wait(
            "load", {"type": "load_tools", "tools": tools_spec}
        )
        _unwrap_control_response(
            task_id=self._runtime_identity,
            operation="load_tools",
            message=msg,
            ok_type="load_ok",
        )

    async def unload_tools(self, names: list[str]) -> None:
        """Ask the subprocess to remove the named tools from its namespace."""
        msg = await self._send_and_wait(
            "unload", {"type": "unload_tools", "names": names}
        )
        _unwrap_control_response(
            task_id=self._runtime_identity,
            operation="unload_tools",
            message=msg,
            ok_type="unload_ok",
        )

    async def exec_module(self, name: str, code: str) -> list[dict[str, str]]:
        """Exec Python code into the sandbox namespace and return discovered tool entries.

        Returns a list of dicts with 'name', 'signature', 'description' for each
        callable discovered in the namespace after execution.
        """
        msg = await self._send_and_wait(
            "exec_module", {"type": "exec_module", "name": name, "code": code}
        )
        normalized = _unwrap_control_response(
            task_id=self._runtime_identity,
            operation="exec_module",
            message=msg,
            ok_type="exec_module_ok",
        )
        tools = normalized.get("tools")
        if not isinstance(tools, list):
            raise SandboxControlProtocolError(
                operation="exec_module",
                failure=_control_failure(
                    task_id=self._runtime_identity,
                    operation="exec_module",
                    reason="control response field 'tools' must be a list",
                    response_type=normalized.get("type"),
                    details={"tools_type": type(tools).__name__},
                ),
            )
        return [item for item in tools if isinstance(item, dict)]

    async def check_code(
        self, code: str, known_public_names: tuple[str, ...] = ()
    ) -> CheckResult:
        """Run static analysis on a code snippet using the live sandbox namespace."""
        msg = await self._send_and_wait(
            "check_code",
            {
                "type": "check_code",
                "code": code,
                "known_public_names": list(known_public_names),
            },
        )
        normalized = _unwrap_control_response(
            task_id=self._runtime_identity,
            operation="check_code",
            message=msg,
            ok_type="check_code_ok",
        )
        errors = normalized.get("errors")
        warnings = normalized.get("warnings")
        if not isinstance(errors, list) or not isinstance(warnings, list):
            raise SandboxControlProtocolError(
                operation="check_code",
                failure=_control_failure(
                    task_id=self._runtime_identity,
                    operation="check_code",
                    reason="control response fields 'errors' and 'warnings' must be lists",
                    response_type=normalized.get("type"),
                    details={
                        "errors_type": type(errors).__name__,
                        "warnings_type": type(warnings).__name__,
                    },
                ),
            )
        return CheckResult(
            errors=tuple(str(item) for item in errors),
            warnings=tuple(str(item) for item in warnings),
        )

    async def dump_current_task_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes | None:
        """Return the current live task namespace snapshot, if available.

        The sandbox hands the envelope and each out-of-band buffer over as
        segments of their own; the returned envelope carries the buffers. A
        buffer whose digest is in ``held_buffers`` crosses as that digest.
        Every namespace-generation segment the reply does not name is released.
        """
        try:
            msg = await self._send_and_wait(
                "dump_current_task_namespace",
                {
                    "type": "dump_current_task_namespace",
                    "held_buffers": sorted(held_buffers),
                },
            )
            normalized = _unwrap_control_response(
                task_id=self._runtime_identity,
                operation="dump_current_task_namespace",
                message=msg,
                ok_type="dump_current_task_namespace_ok",
            )
            namespace_shm_uid = normalized.get("namespace_shm_uid")
            if not isinstance(namespace_shm_uid, str) or not namespace_shm_uid:
                return None
            described = _described_namespace_buffers(
                normalized.get("buffers", []), held_buffers
            )
            if described is None:
                raise SandboxControlProtocolError(
                    operation="dump_current_task_namespace",
                    failure=_control_failure(
                        task_id=self._runtime_identity,
                        operation="dump_current_task_namespace",
                        reason=(
                            "control response field 'buffers' must list each "
                            "buffer's digest and size, and a segment for every "
                            "buffer not held"
                        ),
                        response_type=normalized.get("type"),
                    ),
                )
            payload = await self._consume_namespace_segment(
                namespace_shm_uid,
                field="namespace_shm_uid",
                response_type=normalized.get("type"),
            )
            buffers: list[NamespaceGraphBuffer] = [
                held
                if isinstance(held, HeldNamespaceBuffer)
                else await self._consume_namespace_segment(
                    held,
                    field="buffers",
                    response_type=normalized.get("type"),
                )
                for held in described
            ]
        finally:
            self._namespace_ipc_store.delete_by_purpose(
                self._runtime_identity, BlobPurpose.NAMESPACE_GENERATION
            )
        if not buffers:
            return payload
        generation = decode_generation(payload)
        return encode_generation(
            generation.model_copy(update={"value_graph_buffers": tuple(buffers)})
        )

    async def _consume_namespace_segment(
        self, uid: str, *, field: str, response_type: object
    ) -> bytes:
        consume = partial(
            self._namespace_ipc_store.consume,
            uid,
            expected_purpose=BlobPurpose.NAMESPACE_GENERATION,
            runtime_identity=self._runtime_identity,
        )
        try:
            payload = await to_thread.run_sync(consume)
        except Exception as exc:
            raise SandboxControlProtocolError(
                operation="dump_current_task_namespace",
                failure=_control_failure(
                    task_id=self._runtime_identity,
                    operation="dump_current_task_namespace",
                    reason=(
                        f"control response field {field!r} failed shared "
                        f"memory read type={type(exc).__name__} error={exc}"
                    ),
                    response_type=response_type,
                ),
            ) from exc
        if not isinstance(payload, bytes):
            raise SandboxControlProtocolError(
                operation="dump_current_task_namespace",
                failure=_control_failure(
                    task_id=self._runtime_identity,
                    operation="dump_current_task_namespace",
                    reason="namespace shared-memory payload must decode to bytes",
                    response_type=response_type,
                    details={"payload_type": type(payload).__name__},
                ),
            )
        return payload

    async def restore_current_task_namespace(self, payload: bytes) -> None:
        """Restore one complete namespace generation through volatile SHM IPC."""
        if payload == b"":
            raise ValueError(
                "SandboxProcess.restore_current_task_namespace: payload is empty"
            )
        namespace_shm_uid = self._namespace_ipc_store.put(payload)
        try:
            msg = await self._send_and_wait(
                "restore_current_task_namespace",
                {
                    "type": "restore_current_task_namespace",
                    "namespace_shm_uid": namespace_shm_uid,
                },
            )
            _unwrap_control_response(
                task_id=self._runtime_identity,
                operation="restore_current_task_namespace",
                message=msg,
                ok_type="restore_current_task_namespace_ok",
            )
        finally:
            self._namespace_ipc_store.delete(namespace_shm_uid)

    async def observe_data_plane_namespace(
        self,
        *,
        value_limit: int,
    ) -> AgentDataPlaneNamespaceObservation:
        """Read one typed bounded observation from the live Task namespace."""

        msg = await self._send_and_wait(
            "observe_data_plane_namespace",
            {
                "type": "observe_data_plane_namespace",
                "value_limit": value_limit,
            },
        )
        normalized = _unwrap_control_response(
            task_id=self._runtime_identity,
            operation="observe_data_plane_namespace",
            message=msg,
            ok_type="observe_data_plane_namespace_ok",
        )
        return _validate_namespace_observation(normalized.get("observation"))

    async def prepare_step_runtime(
        self,
        preparation: StepRuntimePreparation,
    ) -> AgentDataPlaneNamespaceObservation:
        """Install typed me and return the matching namespace observation."""

        started_at = time.perf_counter()
        logger.debug(
            "SandboxProcess stage=prepare_step_runtime operation=send task_id={}",
            self._runtime_identity,
        )
        payload = dump_namespace({"preparation": preparation})
        preparation_shm_uid = self._namespace_ipc_store.put(payload)
        try:
            msg = await self._send_and_wait(
                "prepare_step_runtime",
                {
                    "type": "prepare_step_runtime",
                    "preparation_shm_uid": preparation_shm_uid,
                },
            )
            normalized = _unwrap_control_response(
                task_id=self._runtime_identity,
                operation="prepare_step_runtime",
                message=msg,
                ok_type="prepare_step_runtime_ok",
            )
            observation = _validate_namespace_observation(normalized.get("observation"))
            logger.debug(
                "SandboxProcess stage=prepare_step_runtime outcome=ok task_id={} "
                "elapsed_ms={:.1f}",
                self._runtime_identity,
                (time.perf_counter() - started_at) * 1000,
            )
            return observation
        finally:
            self._namespace_ipc_store.delete(preparation_shm_uid)

    async def apply_handle_states(
        self,
        assignments: tuple[HandleStateAssignment, ...],
    ) -> None:
        """Set host-resolved states on every bound Handle each assignment names."""

        msg = await self._send_and_wait(
            "apply_handle_states",
            {
                "type": "apply_handle_states",
                "assignments": [
                    assignment.model_dump(mode="json") for assignment in assignments
                ],
            },
        )
        _unwrap_control_response(
            task_id=self._runtime_identity,
            operation="apply_handle_states",
            message=msg,
            ok_type="apply_handle_states_ok",
        )

    async def _prepare_code_runtime(
        self,
        preparation: CodeRuntimePreparation,
    ) -> None:
        """Install one Code Resource's args while its submission owns the sandbox."""

        payload = dump_namespace({"preparation": preparation})
        preparation_shm_uid = self._namespace_ipc_store.put(payload)
        try:
            msg = await self._send_and_wait(
                "prepare_code_runtime",
                {
                    "type": "prepare_code_runtime",
                    "preparation_shm_uid": preparation_shm_uid,
                },
            )
            _unwrap_control_response(
                task_id=self._runtime_identity,
                operation="prepare_code_runtime",
                message=msg,
                ok_type="prepare_code_runtime_ok",
            )
        finally:
            self._namespace_ipc_store.delete(preparation_shm_uid)

    def track_sandbox_blob(
        self,
        uid: str,
        *,
        purpose: str | None,
        request_id: str | None,
    ) -> None:
        if purpose is None:
            raise ValueError(
                "SandboxProcess.track_sandbox_blob: shared-memory purpose is "
                f"required; uid={uid!r} runtime_identity={self._runtime_identity!r}"
            )
        self._namespace_ipc_store.track(
            uid,
            runtime_identity=self._runtime_identity,
            request_id=request_id,
            purpose=BlobPurpose(purpose),
        )

    def bind_python_value_repository(
        self,
        repository: PythonValueRepository,
    ) -> None:
        self._python_value_repository = repository

    async def project_syscall_reply(
        self,
        request: SandboxSyscallRequest,
        reply: SandboxSyscallReply,
    ) -> SandboxSyscallReply:
        if str(request.name) != "operation.result.read":
            return reply
        outer_outcome = reply.outcome
        if not isinstance(outer_outcome, RecordedSyscallSuccess):
            return reply
        nested_outcome = _OPERATION_RESULT_ADAPTER.validate_python(
            outer_outcome.result.value
        )
        if not isinstance(nested_outcome, RecordedSyscallSuccess):
            return reply
        raw_reference = nested_outcome.result.value
        if not isinstance(raw_reference, dict):
            return reply
        reference_fields = frozenset(raw_reference)
        if reference_fields not in {
            frozenset({"python_value_id"}),
            frozenset({"handle_type", "identity"}),
            frozenset({"handle_type", "identity", "owner_context_id", "owner_run_id"}),
        }:
            return reply
        reference = _PYTHON_RESULT_REF_ADAPTER.validate_python(raw_reference)
        if isinstance(reference, PythonValueRef):
            repository = self._python_value_repository
            if repository is None:
                raise RuntimeError(
                    "SandboxProcess.project_syscall_reply: Python value "
                    "repository is not bound for a referenced Task result; "
                    f"task_id={self._runtime_identity!r} "
                    f"operation_id={request.operation_id!r}"
                )
            read_value = partial(repository.read, reference)
            value = await to_thread.run_sync(read_value)
        elif isinstance(reference, HandleResultRef):
            if not self._handle_classes.is_declared(reference.handle_type):
                raise KeyError(
                    f"Returned Handle type is not declared: {reference.handle_type!r}"
                )
            source_operation_id = None
            if reference.owner_context_id is not None:
                source_operation = (
                    request.arguments.get("operation_id")
                    if isinstance(request.arguments, dict)
                    else None
                )
                if not isinstance(source_operation, str) or not source_operation:
                    raise ValueError(
                        "SandboxProcess.project_syscall_reply: a Run-returned "
                        "Handle requires the exact source Run operation"
                    )
                source_operation_id = OperationId(source_operation)
            handle_transfer = ReturnedHandleTransfer(
                reference=reference,
                source_operation_id=(
                    None
                    if source_operation_id is None
                    else OperationId(source_operation_id)
                ),
            )
            value = PythonValueGraph(payload=dump_namespace(handle_transfer))
        else:
            raise TypeError(
                "SandboxProcess.project_syscall_reply: unregistered Python "
                "result reference; "
                f"reference_type={type(reference).__qualname__!r}"
            )
        put_value = partial(self._namespace_ipc_store.put_python_value, value)
        transfer = PythonValueTransfer(
            shared_memory_uid=await to_thread.run_sync(put_value)
        )
        projected_nested = nested_outcome.model_copy(
            update={
                "result": nested_outcome.result.model_copy(
                    update={"value": transfer.model_dump(mode="json")}
                )
            }
        )
        projected_outer = outer_outcome.model_copy(
            update={
                "result": outer_outcome.result.model_copy(
                    update={"value": projected_nested.model_dump(mode="json")}
                )
            }
        )
        return reply.model_copy(update={"outcome": projected_outer})

    def consume_projected_python_value(self, uid: str) -> None:
        self._namespace_ipc_store.delete(uid, runtime_identity=self._runtime_identity)

    def set_syscall_handler(self, handler: OnSyscallCallback | None) -> None:
        """Set (or clear) the syscall callback invoked for each sandbox syscall_request."""
        self._on_syscall = handler

    # ── Internal: message dispatch ─────────────────────────────────────────────

    def _dispatch_message(
        self, msg: dict[str, Any]
    ) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        """Route a decoded message dict to the appropriate pending future or task."""
        dispatch_message(self, msg)

    # ── Internal: stderr logger ────────────────────────────────────────────────

    async def _stderr_logger(self) -> None:
        """Drain stderr and forward every line through loguru at the original log level.

        Sandbox processes use loguru and emit structured lines like:
            2024-01-01 00:00:00.000 | DEBUG | module:func:lineno - message
        Parse the level token and re-emit at that level; fall back to WARNING
        for unrecognised lines (e.g. tracebacks, raw prints to stderr).
        """
        await stderr_logger(self)

    # Event dispatching is handled by the ZMQHub's single reader task,
    # which calls _dispatch_message() directly via the registered handler.

    async def _exit_watcher(self) -> None:
        """Crash all pending futures immediately when the subprocess exits unexpectedly.

        Process exit is the sole subprocess-loss signal for every owned waiter.
        """
        await exit_watcher(self, SandboxCrashError)

    async def _handle_syscall(
        self, msg: dict[str, Any]
    ) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        await handle_syscall(self, msg, submission=self._exec_submission)

    # ── Send to subprocess via ZMQHub ROUTER ──────────────────────────────────

    async def _send(
        self,
        msg: dict[str, Any],
        *,
        deadline: LocalDeadline,
    ) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        # Every host-to-subprocess command funnels through here, so asking the
        # lifecycle once is the whole answer for all of them. A caller that
        # counted out its own timeout instead would only be correct while that
        # timeout stayed short.
        state = self._lifecycle.state
        if state is not SandboxProcessState.CONNECTED:
            returncode = (
                self._bootstrap.returncode if self._bootstrap is not None else None
            )
            raise SandboxCrashError(
                "SandboxProcess._send: the sandbox subprocess cannot accept work; "
                f"task_id={self._runtime_identity!r} lifecycle_state={state.value!r} "
                f"message_type={msg.get('type')!r} returncode={returncode!r} "
                "expected=connected",
                returncode=returncode,
            )
        try:
            await send(self, msg, deadline=deadline)
        except ZMQPeerUnreachable as unreachable:
            # A departed peer is this subprocess's loss, not the channel's, and
            # every caller of a sandbox command reads sandbox failures.
            self.kill_process(reason="send_peer_unreachable")
            raise SandboxCrashError(
                "SandboxProcess._send: the sandbox subprocess is running but "
                f"its command channel no longer reaches it; task_id={self._runtime_identity!r} "
                f"message_type={msg.get('type')!r} pid={self.pid!r} "
                f"reason={unreachable}"
            ) from unreachable
