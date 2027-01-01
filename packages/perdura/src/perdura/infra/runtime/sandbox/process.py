"""SandboxProcess — manages the isolated Python subprocess and its channel.

One instance per resident Context process. run_code() submits one CodeRun and
returns when the subprocess reports its result. While code runs, each
syscall_request from the subprocess goes through the on_syscall callback.
"""

import asyncio
import contextvars
import math
import os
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
    Any,  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
)

import anyio
import psutil
from anyio import to_thread
from anyio.lowlevel import checkpoint_if_cancelled
from loguru import logger
from opentelemetry.trace import StatusCode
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
    OnSyscallCallback,
    SandboxProfile,
    SyscallHandlerStepAbort,
)
from perdura.abi.execution.sandbox_submission import (
    SandboxSubmission,
    SandboxSubmissionKind,
)
from perdura.abi.execution.syscall import (
    OperationResult,
    RecordedSyscallSuccess,
    SandboxSyscallReply,
    SandboxSyscallRequest,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.plugin.access_level import FilesystemObjectExtent
from perdura.abi.plugin.network_permission import NetworkPermissionAdmission
from perdura.abi.plugin.permission import (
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
from perdura.infra.persistence.context.layout import (
    sandbox_patch_config_path,
    sandbox_profile_path,
)
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ProcessRegistry,
)
from perdura.infra.process.process_broker import ProcessBrokerLost
from perdura.infra.process.process_liveness import (
    kill_process_identity,
    process_identity_is_stopped,
)
from perdura.infra.process.process_memory import read_process_memory
from perdura.infra.runtime.execution.python_runtime_source import PythonRuntimeSource
from perdura.infra.runtime.execution.run_sandbox_profile import (
    CompiledRunSandboxProfile,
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
    CODE_RUN_RESULT,
    CODE_RUN_START,
    CodeRunExit,
    CodeRunFileLimit,
    CodeRunLoopBlock,
    SandboxCodeRunResult,
    read_code_run_loop_block,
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
    CallPlace,
    SandboxBoundaryFailure,
    TellTaskFailure,
    dispatch_message,
    exit_watcher,
    send,
    stderr_logger,
)
from perdura.infra.runtime.sandbox.process_launch import (
    build_subprocess_cmd,
    find_venv_python,
    isolated_bootstrap_script,
)
from perdura.infra.runtime.sandbox.sandbox_channel import (
    LARGE_ATTACHMENT_BYTES,
    AttachmentLimit,
    ChannelMessage,
    SandboxChannel,
    SandboxChannelClosed,
)
from perdura.infra.runtime.sandbox.send_places import SendPlaces
from perdura.infra.runtime.sandbox.spare_sandbox import (
    BoundSpare,
    SpareLaunch,
    SpareSandboxProcesses,
    seatbelt_confines,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import NamespaceCredential
from perdura.infra.telemetry.otel import get_tracer, inject_trace_context
from perdura.kernel.config import SecurityConfig
from perdura.kernel.context.code_run_primitives import CodeRunStopPoint
from perdura.kernel.context.code_run_state import CodeRunId
from perdura.kernel.context.filesystem_sources import FilesystemSourceRegistry
from perdura.kernel.execution.handle_registry import HandleClassRegistry
from perdura.kernel.execution.namespace_generation import (
    HeldNamespaceBuffer,
    NamespaceGraphBuffer,
    NamespacePayloadChecksum,
    NamespaceRestoreLosses,
    dump_namespace,
)
from perdura.kernel.execution.namespace_state import (
    CodeRunContextBinding,
    CodeRuntimePreparation,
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
    SandboxUnreachable,
    TaskEnvironmentUnavailable,
)
from perdura.primitive.durable_io import make_directories
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    RunId,
    StepId,
)
from pydantic import TypeAdapter
from returns.result import Failure, Result, Success
from transitions import Machine, MachineError

# Type-boundary rationale: CONNECTED and sandbox_ready carry the existing
# bootstrap IPC payload, whose schema is owned by the sandbox subprocess protocol.
type _SandboxBootPayload = dict[str, Any]


_OPERATION_RESULT_ADAPTER = TypeAdapter(OperationResult)
_PYTHON_RESULT_REF_ADAPTER = TypeAdapter(PythonResultRef)
_RESTORE_LOSSES = TypeAdapter(NamespaceRestoreLosses)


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


def _release_response_future[T](future: asyncio.Future[T]) -> None:
    """Finish the dispatch caller's ownership without replacing its outcome."""
    if not future.done():
        future.cancel()
    if not future.cancelled():
        future.exception()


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
    STARTING = "starting"
    CONNECTED = "connected"
    FAILED = "failed"
    CLOSING = "closing"
    CLOSED = "closed"


class SandboxProcessLifecycle:
    """Finite-state authority for one sandbox subprocess boot lifetime."""

    def __init__(self) -> None:
        state = SandboxProcessState
        self.state = state.NEW
        self._machine = Machine(
            model=self,
            states=state,
            initial=state.NEW,
            auto_transitions=False,
            transitions=[
                ["_fsm_begin", state.NEW, state.STARTING],
                ["_fsm_connect", state.STARTING, state.CONNECTED],
                [
                    "_fsm_fail",
                    [state.STARTING, state.CONNECTED, state.CLOSING],
                    state.FAILED,
                ],
                ["_fsm_close", state.NEW, state.CLOSED],
                [
                    "_fsm_close",
                    [state.STARTING, state.CONNECTED, state.FAILED],
                    state.CLOSING,
                ],
                ["_fsm_cleanup_complete", state.CLOSING, state.CLOSED],
            ],
        )

    def begin(self) -> None:
        self._machine.dispatch("_fsm_begin")

    def connect(self) -> None:
        self._machine.dispatch("_fsm_connect")

    def fail(self) -> None:
        if self.state is not SandboxProcessState.FAILED:
            self._machine.dispatch("_fsm_fail")

    def close(self) -> None:
        if self.state is not SandboxProcessState.CLOSED:
            self._machine.dispatch("_fsm_close")

    def cleanup_complete(self) -> None:
        self._machine.dispatch("_fsm_cleanup_complete")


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


def _dumped_generation(
    message: dict[str, Any], held_buffers: frozenset[NamespacePayloadChecksum]
) -> tuple[bytes, tuple[NamespaceGraphBuffer, ...]] | None:
    """The envelope of a dump and its buffers in order; None if malformed.

    The attachments are the envelope and then each buffer not named as held.
    A held buffer must be one of ``held_buffers``: the sandbox can name only
    what the Host offered.
    """

    described = message.get("buffers")
    attachments = iter(message.get("attachments", ()))
    envelope = next(attachments, None)
    if envelope is None or not isinstance(described, list):
        return None
    buffers: list[NamespaceGraphBuffer] = []
    for entry in described:
        if not isinstance(entry, dict):
            return None
        digest, size = entry.get("sha256"), entry.get("size")
        if not isinstance(digest, str) or type(size) is not int or size < 1:
            return None
        if entry.get("held") is True:
            if digest not in held_buffers:
                return None
            buffers.append(
                HeldNamespaceBuffer(
                    payload_size=size, sha256=NamespacePayloadChecksum(digest)
                )
            )
            continue
        buffer = next(attachments, None)
        if buffer is None or len(buffer) != size:
            return None
        buffers.append(buffer)
    if next(attachments, None) is not None:
        return None
    return envelope, tuple(buffers)


def _with_its_buffers(
    envelope: bytes, buffers: tuple[NamespaceGraphBuffer, ...]
) -> bytes:
    generation = decode_generation(envelope)
    return encode_generation(
        generation.model_copy(update={"value_graph_buffers": buffers})
    )


def _namespace_dump_limit() -> int:
    """The most new bytes one namespace dump may bring: half of this memory.

    The sandbox holds the values while the Host holds what it sends, so a
    larger dump has no room on this machine.
    """

    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // 2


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
    host_environment: HostExecutionSnapshot
    context_id: ContextId
    run_id: RunId | None
    handle_classes: HandleClassRegistry
    storage_available: Callable[[], bool] | None = None
    # Accepted and unused until the code that passes them drops them.
    shared_blob_owners_root: Path | None = None
    venv_python: Path | None = None
    python_runtime_source: Callable[[], Awaitable[PythonRuntimeSource]] | None = None
    silence_timeout: float = 30.0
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
    filesystem_ownership: tuple[PermissionRequirement, ...] = ()
    filesystem_bindings: tuple[PlannedFilesystemBinding, ...] = ()
    # Compiles the profile again once the Task's environment exists: a profile
    # compiled before that grants no interpreter. Its argument has no use left.
    runtime_ipc_profile: Callable[[None], CompiledRunSandboxProfile] | None = None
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


# How often a stopped sandbox process is asked whether it runs again.
_STOPPED_PROCESS_POLL_SECONDS = 0.05


class SandboxProcess:
    """Manages one sandboxed Python subprocess over the socketpair it inherits.

    This class owns the subprocess handle, the Host's end of its channel and
    the per-run state.

    ``runtime_identity`` is which boot this is -- the runtime-artifact-naming
    identity -- not necessarily the owning Task's
    identity. It is `str(task_id)` for an ordinary Task attempt, and a distinct
    synthetic identity (e.g. `code-<operation_id>`) for a nested Code Resource
    run that must not collide with the Task's own artifacts or process-home
    lease.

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
            )
        )
        await sandbox.start()
        ...
        result = await sandbox.run_code(
            submission=submission,
            canonical_code=code,
            code_preparation=preparation,
            context=context,
        )
        ...
        await sandbox.aclose()
    """

    def __init__(self, launch: SandboxLaunchConfig) -> None:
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
        self._filesystem_ownership = launch.filesystem_ownership
        self._filesystem_planned_bindings = launch.filesystem_bindings
        self._filesystem_intents: tuple[FilesystemBindIntent, ...] = ()
        self._native_filesystem_bindings: tuple[NativeFilesystemBinding, ...] = ()
        self._filesystem_denial_masks: tuple[NativeFilesystemDenialMask, ...] = ()
        self._filesystem_launch_lease: NativeFilesystemLaunchLease | None = None
        self._filesystem_view: HeldFilesystemView | None = None
        self._bootstrap_view: BootstrapViewObservation | None = None
        self._filesystem_anchors: list[HeldDirectoryAnchor | HeldFileAnchor] = []
        self._process_boundary = launch.process_boundary
        self._runtime_identity: str = launch.runtime_identity
        self._context_id = launch.context_id
        self._run_id = launch.run_id
        self._handle_classes = launch.handle_classes
        # CodeRuns running at once, each named by its submission token.
        self._code_run_submissions: dict[str, SandboxSubmission] = {}
        self._code_run_futures: dict[str, asyncio.Future[SandboxCodeRunResult]] = {}
        # The host calls each running CodeRun made, which its end follows.
        self._code_run_handlers: dict[str, set[asyncio.Task[None]]] = {}
        self._code_run_ends: dict[str, anyio.Event] = {}
        self._code_run_send_places: dict[str, SendPlaces] = {}
        # Every CodeRun this process was sent, set once its start is written. It
        # outlives the CodeRun: a late cancel must not take ended code for unsent.
        self._code_run_sends: dict[str, anyio.Event] = {}
        self._code_run_aborts: dict[str, SyscallHandlerStepAbort] = {}
        self._timezone_name: str | None = launch.timezone_name
        self._venv_python: Path | None = launch.venv_python or find_venv_python(
            launch.environment_root
        )
        self._python_runtime_source = launch.python_runtime_source
        self._silence_timeout = launch.silence_timeout
        self._channel: SandboxChannel | None = None
        # Why this Host ended the sandbox, when what it sent was refused.
        self._channel_failure: Exception | None = None
        self._dump_limit = _namespace_dump_limit()
        file_size_mb = launch.security_config.rlimit_fsize_mb
        # The largest object the sandbox can make, which bounds each attachment.
        self._object_limit = (
            min(int(file_size_mb * 1024 * 1024), self._dump_limit)
            if file_size_mb
            else self._dump_limit
        )
        # Held from reading a stored value to queueing it, so a sandbox that
        # asks for many values has the Host load them one after another.
        self._value_reply = asyncio.Lock()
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
        self._process_registry: ProcessRegistry | None = launch.process_registry
        self._spare_processes = launch.spare_processes
        self._egress_socket_path = launch.egress_socket_path
        self._network_admission = launch.network_admission
        self._task_session_controlled_routes = launch.task_session_controlled_routes
        self._egress_server: UnixEgressServer | None = None
        self._sandbox_profile: SandboxProfile | None = (
            launch.sandbox_profile or SandboxProfile(profile_id="default")
        )
        if launch.runtime_ipc_profile is not None:
            compiled = launch.runtime_ipc_profile(None)
            self._sandbox_profile = compiled.profile
            self._filesystem_sources = compiled.sources
            self._filesystem_ownership = compiled.ownership
            self._filesystem_planned_bindings = compiled.bindings
        self._python_value_repository: PythonValueRepository | None = None
        self._lifecycle = SandboxProcessLifecycle()
        self._bootstrap: ManagedProcess | None = None
        # The script the last launch command names, read when its child exits
        # before exporting its view.
        self._bootstrap_script: Path | None = None
        self._on_syscall: OnSyscallCallback | None = None
        self._call_place: CallPlace | None = None
        self._tell_task_failure: TellTaskFailure | None = None
        # Pending one-shot responses keyed by a unique seq string.
        self._pending_responses: dict[
            str, asyncio.Future[Any]
        ] = {}  # Type-boundary rationale: future payload determined by syscall handler at runtime
        self._seq_counter = _count()
        # In-flight handle_syscall tasks — cancelled on close to prevent leaks
        self._syscall_tasks: set[asyncio.Task[None]] = set()
        self._closing: bool = False
        self._close_finished: asyncio.Event = asyncio.Event()
        self._patch_config_path: Path | None = None
        # Set when the sandbox code awaiting a wait-only syscall stops waiting.
        self._abandoned_waits: dict[str, anyio.Event] = {}
        self._stderr_logger_task: asyncio.Task[None] | None = None
        self._exit_watcher_task: asyncio.Task[None] | None = None
        self._handshake_exit_task: asyncio.Task[int | None] | None = None
        self._expected_process_exit_reason: str | None = None
        self._stderr_lines: list[str] = []
        # What the span of the current start says besides its two times.
        self._boot_attributes: dict[str, float] = {}

    # ── Lifecycle ──────────────────────────────────────────────────────────────

    @property
    def lifecycle_state(self) -> SandboxProcessState:
        return self._lifecycle.state

    @property
    def accepts_code(self) -> bool:
        """Whether code sent now can run: nothing says this process has ended.

        An exit the Host asked for leaves the lifecycle connected, and a dead
        process loses its channel before its exit is confirmed.
        """

        return (
            self._lifecycle.state is SandboxProcessState.CONNECTED
            and self._expected_process_exit_reason is None
            and self._channel is not None
            and self._channel.is_open
            and self._bootstrap is not None
            and self._bootstrap.is_alive
        )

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
            security_config=self._config,
            compute_ceilings=self._compute_ceilings,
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
        patch_config_path = self._write_patch_config_file(self._make_patch_config())
        return build_sandbox_env(
            host_environment=self._host_environment,
            host_execution=self._config.host_execution,
            patch_config_path=patch_config_path,
            runtime_identity=self._runtime_identity,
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

    def _emit_boot_span(
        self, started_at_ns: int, failure: BaseException | None
    ) -> None:
        """Record one start, successful or failed, as a span with explicit times."""

        attributes: dict[str, str | int | float] = {
            "perdura.runtime_identity": self._runtime_identity,
            **self._boot_attributes,
        }
        if self._run_id is not None:
            attributes["perdura.run_id"] = str(self._run_id)
            attributes["perdura.context_id"] = str(self._context_id)
        if isinstance(failure, SandboxCrashError) and failure.returncode is not None:
            attributes["sandbox.child_returncode"] = failure.returncode
        span = get_tracer().start_span(
            "sandbox.boot",
            start_time=started_at_ns,
            attributes=attributes,
        )
        if failure is not None:
            span.set_status(
                StatusCode.ERROR,
                description=str(failure) or type(failure).__name__,
            )
        span.end()

    async def start(self) -> None:
        boot_started_at_ns = time.time_ns()
        logger.debug(
            f"[sandbox] starting subprocess workdir={self._workdir} task_id={self._runtime_identity}"
        )
        if provider_stop_marked():
            # Already-marked host stop admits no new child. A lifecycle that
            # has not spawned closes. A boot that already finished is not in
            # NEW, and this refusal does not kill it.
            if self._lifecycle.state is SandboxProcessState.NEW:
                await self.aclose()
            raise SandboxCrashError(
                f"{_HOST_STOP_BOOT_REASON} task_id={self._runtime_identity!r}"
            )
        if self._lifecycle.state is SandboxProcessState.CLOSED:
            self._lifecycle = SandboxProcessLifecycle()
        if self._lifecycle.state is not SandboxProcessState.NEW:
            raise MachineError(
                "SandboxProcess.start requires a fresh lifecycle "
                f"task_id={self._runtime_identity!r} state={self._lifecycle.state.value!r}"
            )
        await self._start_fresh_lifecycle(boot_started_at_ns)

    async def _start_fresh_lifecycle(self, boot_started_at_ns: int) -> None:
        self._closing = False
        self._channel_failure = None
        self._close_finished = asyncio.Event()
        self._boot_attributes = {}
        self._lifecycle.begin()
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
                        ownership, boot_started_at_ns=boot_started_at_ns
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
            await self._handle_boot_failure(exc, boot_started_at_ns=boot_started_at_ns)
            raise

    async def _boot_child(
        self,
        ownership: _UnfinishedBootOwnership,
        *,
        boot_started_at_ns: int,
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
        proc = await self._spawn_bootstrap(cmd, env)
        self._boot_attributes["sandbox.spawn_ms"] = (
            time.monotonic() - spawn_started_at
        ) * 1000.0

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
        channel = self._channel
        if channel is None:
            raise RuntimeError("A spawned sandbox process requires its channel")
        exit_task = loop.create_task(
            proc.wait(),
            name="sandbox-handshake-exit",
        )
        # Owned by the instance, not by this frame: a close entered from
        # anywhere cancels it through the one path that cancels every
        # other task this process owns.
        self._handshake_exit_task = exit_task
        timeout = self._silence_timeout if self._silence_timeout > 0 else None
        if timeout is None:
            logger.warning(
                "[sandbox] handshake timeout is disabled "
                f"(sandbox_silence_timeout={self._silence_timeout!r}); will wait "
                f"indefinitely for CONNECTED task_id={self._runtime_identity}"
            )
        logger.debug(
            f"[sandbox] awaiting sandbox transport task_id={self._runtime_identity} "
            f"timeout={timeout}"
        )
        boot_deadline = None if timeout is None else time.monotonic() + timeout

        await self._await_boot_connected(channel.connected, exit_task, boot_deadline)
        await self._await_boot_ready(channel.ready, exit_task, boot_deadline)
        if not ownership.claim_completion():
            self._cancel_unfinished_boot(
                observed_condition=(
                    "shared host stop marked before the sandbox boot finished"
                )
            )
        self._finish_boot(boot_started_at_ns)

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
        raise SandboxCrashError(
            f"{_HOST_STOP_BOOT_REASON}: {observed_condition} "
            f"task_id={self._runtime_identity!r}"
        )

    async def _wait_boot_or_host_stop[T](
        self,
        tasks: list[asyncio.Future[T]],
        boot_deadline: float | None,
    ) -> tuple[set[asyncio.Future[T]], set[asyncio.Future[T]], bool]:
        """Race the boot tasks against the bound host stop.

        The stop wait uses the boot deadline that is already in force. A stop
        that wins before the child connects or becomes ready is reported
        separately from a transport timeout.
        """

        stop_task: asyncio.Task[bool] | None = None
        waiting: list[asyncio.Future[T] | asyncio.Task[bool]] = list(tasks)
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
                patch_config_path=Path("/dev/null"),
                runtime_identity="",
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

        Until the child runs, its launchers hold the channel too, so its end of
        stream may come later than the child's exit. A close that kills the
        child while this wait is pending ends it through the child's own exit.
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
                if isinstance(observation.platform_view, LinuxNamespaceView):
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
                acknowledge_bootstrap_view(receiver, observation)
                self._channel = await SandboxChannel.open(
                    receiver,
                    on_message=self._dispatch_message,
                    on_end=self._end_unreachable_process,
                    attachment_limits={
                        CODE_RUN_RESULT: AttachmentLimit(
                            each=self._object_limit, total=self._object_limit
                        ),
                        "dump_current_task_namespace_ok": AttachmentLimit(
                            each=self._object_limit, total=self._dump_limit
                        ),
                    },
                )
            except BaseException:
                await view.aclose()
                raise
            self._filesystem_view = view
        finally:
            sender.close()
            if self._channel is None:
                receiver.close()
        return self._bootstrap

    async def _await_boot_connected(
        self,
        connection_task: asyncio.Future[_SandboxBootPayload],
        exit_task: asyncio.Task[int | None],
        boot_deadline: float | None,
    ) -> None:
        connection_wait_started_at = time.monotonic()
        done, pending, stop_won = await self._wait_boot_or_host_stop(
            [connection_task, exit_task],
            boot_deadline,
        )
        self._boot_attributes["sandbox.connected_wait_ms"] = (
            time.monotonic() - connection_wait_started_at
        ) * 1000.0
        if exit_task not in done and connection_task not in done and stop_won:
            # The stop won before CONNECTED. This is not a transport timeout,
            # and the owner close reaps the child the boot already spawned.
            self._cancel_unfinished_boot(
                observed_condition=(
                    "shared host stop marked before the sandbox connected"
                )
            )
        if not done:
            stderr_snippet = await self._stop_stderr_logger_and_read()
            raise SandboxCrashError(
                f"Sandbox transport connection timed out after "
                f"{self._silence_timeout}s\n"
                f"stderr: {stderr_snippet or '(empty)'}",
            )
        if exit_task in done:
            returncode = exit_task.result()
            stderr_snippet = await self._stop_stderr_logger_and_read()
            if returncode == RUNTIME_UNIMPORTABLE_EXIT_CODE:
                raise TaskEnvironmentUnavailable(
                    "the sandbox runtime could not import its bootstrap; "
                    f"stderr: {stderr_snippet or '(empty)'}"
                )
            raise SandboxCrashError(
                f"Sandbox subprocess exited before it connected (rc={returncode})\n"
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
        payload = connection_task.result()
        for name in ("bootstrap_entry_ms", "pre_main_ms", "module_import_ms"):
            self._boot_attributes[f"sandbox.{name}"] = float(payload.get(name, 0.0))
        self._lifecycle.connect()
        logger.debug(
            f"[sandbox] transport connected task_id={self._runtime_identity} pid={self.pid}; "
            "awaiting runtime readiness"
        )

    async def _await_boot_ready(
        self,
        ready_task: asyncio.Future[_SandboxBootPayload],
        exit_task: asyncio.Task[int | None],
        boot_deadline: float | None,
    ) -> None:
        ready_wait_started_at = time.monotonic()
        ready_done, ready_pending, stop_won = await self._wait_boot_or_host_stop(
            [ready_task, exit_task],
            boot_deadline,
        )
        self._boot_attributes["sandbox.ready_wait_ms"] = (
            time.monotonic() - ready_wait_started_at
        ) * 1000.0
        if exit_task not in ready_done and ready_task not in ready_done and stop_won:
            self._cancel_unfinished_boot(
                observed_condition=(
                    "shared host stop marked after the sandbox connected "
                    "and before sandbox_ready"
                )
            )
        if not ready_done:
            stderr_snippet = await self._stop_stderr_logger_and_read()
            raise SandboxCrashError(
                f"Sandbox runtime readiness timed out after "
                f"{self._silence_timeout}s\n"
                f"stderr: {stderr_snippet or '(empty)'}",
            )
        if exit_task in ready_done:
            returncode = exit_task.result()
            stderr_snippet = await self._stop_stderr_logger_and_read()
            raise SandboxCrashError(
                "Sandbox subprocess exited before runtime readiness "
                f"(rc={returncode})\n"
                f"stderr: {stderr_snippet or '(empty)'}",
                returncode=returncode,
            )
        for task in ready_pending:
            task.cancel()
        await asyncio.gather(*ready_pending, return_exceptions=True)
        ready_task.result()

    def _finish_boot(self, boot_started_at_ns: int) -> None:
        self._handshake_exit_task = None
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
        self._emit_boot_span(boot_started_at_ns, None)
        self._cleanup_patch_config_file()

    async def _handle_boot_failure(
        self, exc: BaseException, *, boot_started_at_ns: int
    ) -> None:
        if self._lifecycle.state not in {
            SandboxProcessState.CLOSING,
            SandboxProcessState.CLOSED,
        }:
            self._lifecycle.fail()
        try:
            await self.aclose()
        except BaseException as cleanup_exc:
            logger.exception(
                "[sandbox] cleanup failed after boot failure "
                f"task_id={self._runtime_identity}: {cleanup_exc}"
            )
        self._emit_boot_span(boot_started_at_ns, exc)
        if isinstance(exc, Exception):
            # The span needs an exporter; the Host's own log needs none.
            logger.error(
                f"[sandbox] start failed task_id={self._runtime_identity} "
                f"type={type(exc).__name__}: {exc}"
            )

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
        aclose() will later reap the process and release its channel.
        """
        if self._bootstrap is not None and self._bootstrap.is_alive:
            self._expected_process_exit_reason = reason
            self._bootstrap.kill()

    def _end_unreachable_process(self, refused: Exception | None = None) -> None:
        """End a process whose channel closed, keeping its own exit status.

        `refused` is what this Host could not accept from it, if that is why.

        The kernel closes the channel when the process dies, after the death
        handler wrote its core dump; the signal then changes nothing. A
        process that closed its end alive can do no more work. Either way the
        exit watcher reports the loss.

        The signal goes to the sandbox's Python, not to a launcher around it:
        bubblewrap reports that exit status only after the channel has ended.
        """
        self._channel_failure = self._channel_failure or refused
        view = self._bootstrap_view
        if view is not None and view.sender != view.spawn:
            kill_process_identity(view.sender)
        elif self._bootstrap is not None and self._bootstrap.is_alive:
            self._bootstrap.kill()

    def abandon_step_for_suspended_authorization(self) -> None:
        """Stop the process without delivering a syscall result.

        Host stop suspended an authorization wait. The operation stays at its
        recorded phase. A syscall result would finish that call, so the code
        observes a sandbox stop instead and the Host can release it.
        """

        self.kill_process(reason="authorization_wait_suspended")

    async def aclose(self) -> None:
        """Terminate the sandbox subprocess and release all resources.

        Must be awaited while the event loop is still running so that
        ``proc.wait()`` can drain the asyncio subprocess transport cleanly.
        Skipping the await causes ``BaseSubprocessTransport.__del__`` to fire
        after loop closure, raising ``RuntimeError: Event loop is closed``.

        Shielded from cancellation so that proc.kill() always executes even
        when the caller is cancelled (e.g. asyncio.wait_for timeout). The shield
        is why the scope carries its own deadline: a caller cannot supply one
        through it, and its immediate caller (the resident code host's teardown) is
        shielded too.
        """
        logger.debug(
            f"[sandbox] aclose task_id={self._runtime_identity} pid={self.pid}",
        )
        with anyio.move_on_after(
            SANDBOX_CLOSE_BUDGET_SECONDS, shield=True
        ) as close_scope:
            await self._close_once()
        if (
            not close_scope.cancelled_caught
            and self._lifecycle.state is SandboxProcessState.CLOSED
        ):
            return
        if self._bootstrap is not None and self._bootstrap.is_alive:
            logger.error(
                "process.py:SandboxProcess.aclose: child exit remains unconfirmed; "
                f"task_id={self._runtime_identity!r} pid={self.pid!r}"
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
            raise
        finally:
            self._close_finished.set()

    async def _cleanup_owned_resources(self) -> None:
        if self._lifecycle.state is SandboxProcessState.CLOSED:
            return
        self._lifecycle.close()
        if self._lifecycle.state is SandboxProcessState.CLOSED:
            return

        bg_tasks, syscall_tasks = self._close_background_work()
        returncode: int | None = None
        dependencies_released = False
        try:
            returncode = await self._close_subprocess()
            if self._bootstrap is None or not self._bootstrap.is_alive:
                if self._filesystem_view is not None:
                    await self._filesystem_view.aclose()
                    self._filesystem_view = None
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
            )

    def _finish_close(
        self,
        returncode: int | None,
        *,
        dependencies_released: bool,
    ) -> None:
        """Record the terminal facts of a close, whatever else got that far.

        Synchronous by construction: these must hold even when the close budget
        expired. Unconfirmed child or dependency release remains a failed
        lifecycle; only confirmed release permits a fresh sandbox to start.
        """
        self._close_channel()
        self._settle_pending_futures(
            returncode=returncode,
            stderr_snippet="",
        )
        child_exited = self._bootstrap is None or not self._bootstrap.is_alive
        if child_exited:
            self._cleanup_patch_config_file()
        if self._lifecycle.state is SandboxProcessState.CLOSING:
            if child_exited and dependencies_released:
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
                self._handshake_exit_task,
            )
            if t is not None
        ]
        self._stderr_logger_task = None
        self._exit_watcher_task = None
        self._handshake_exit_task = None
        for task in bg_tasks:
            task.cancel()

        syscall_tasks = list(self._syscall_tasks)
        for task in syscall_tasks:
            task.cancel()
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

    def _close_channel(self) -> None:
        channel, self._channel = self._channel, None
        if channel is not None:
            channel.close()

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
        self.fail_running_code(crash)

    @property
    def pid(self) -> int | None:
        """Return the sandbox subprocess PID, or None if not yet started or already stopped."""
        if self._bootstrap is None:
            return None
        return self._bootstrap.pid

    def memory_bytes(self) -> int:
        """What the process and those it started hold in memory now."""

        try:
            return sum(read_process_memory(self.pid)) if self.pid else 0
        except psutil.NoSuchProcess:
            return 0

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
        `SandboxCrashError`. A caller already cancelled sends nothing.
        """

        if submission.kind is not SandboxSubmissionKind.CODE_RESOURCE:
            raise ValueError("run_code runs Code Resource submissions only")
        token = str(submission.token)
        if token in self._code_run_futures:
            raise ValueError(f"CodeRun is already running: {token!r}")
        future: asyncio.Future[SandboxCodeRunResult] = (
            asyncio.get_running_loop().create_future()
        )
        # Nothing suspends between this and the entry that says it is sent.
        await checkpoint_if_cancelled()
        preparation = dump_namespace(
            {"preparation": code_preparation, "context": context}
        )
        sent = self._code_run_sends[token] = anyio.Event()
        self._code_run_submissions[token] = submission
        self._code_run_futures[token] = future
        self._code_run_handlers[token] = set()
        self._code_run_ends[token] = anyio.Event()
        self._code_run_send_places[token] = SendPlaces()
        try:
            try:
                await self._send(
                    {
                        "type": CODE_RUN_START,
                        "submission_token": token,
                        "code": canonical_code,
                        "attachments": [preparation],
                        "trace_context": inject_trace_context(),
                        "file_limit": None
                        if file_limit is None
                        else {
                            **file_boundary_config(file_limit.profile),
                            "reason": file_limit.reason,
                        },
                    }
                )
            finally:
                sent.set()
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
            return self._attribute_address_space_ceiling(result)
        finally:
            self._code_run_aborts.pop(token, None)
            self._code_run_submissions.pop(token, None)
            self._code_run_futures.pop(token, None)
            self._code_run_handlers.pop(token, None)
            self._code_run_ends.pop(token, None)
            self._code_run_send_places.pop(token, None)
            _release_response_future(future)

    def _attribute_address_space_ceiling(
        self, result: SandboxCodeRunResult
    ) -> SandboxCodeRunResult:
        """Name the address-space ceiling on code whose allocation exceeded it.

        The ceiling surfaces inside the process as an ordinary `MemoryError`,
        so the failure says which configured ceiling the allocation met.
        """

        configured = self._compute_ceilings.rlimit_as_mb
        if (
            not configured
            or result.exit is not CodeRunExit.FAILED
            or result.exception_type != MemoryError.__name__
        ):
            return result
        attribution = (
            "The allocation exceeded the address-space ceiling; "
            f"ceiling={_ADDRESS_SPACE_CEILING_KEY} "
            f"configured_value={configured} unit=MiB"
        )
        detail = f"{result.detail}\n{attribution}" if result.detail else attribution
        return replace(result, detail=detail)

    def refused_message_crash(self, returncode: int | None) -> SandboxCrashError | None:
        """Name what the sandbox sent when this Host ended it for that."""

        if self._channel_failure is None:
            return None
        return SandboxCrashError(
            "The sandbox process was stopped because the Host cannot accept what "
            f"it sent: {self._channel_failure}",
            returncode=returncode,
        )

    def cpu_ceiling_crash(
        self, returncode: int | None
    ) -> SandboxComputeCeilingExceeded | None:
        """Name the CPU ceiling when the kernel ended the process on it.

        The process dies on SIGXCPU only when a CPU ceiling is installed, so
        that exit status alone attributes the death to the ceiling.
        """

        configured = self._compute_ceilings.rlimit_cpu_seconds
        if not configured or returncode not in CPU_CEILING_TERMINATION_RETURNCODES:
            return None
        return SandboxComputeCeilingExceeded(
            "The code used up its CPU ceiling and the sandbox process was "
            f"stopped; ceiling={_CPU_CEILING_KEY} configured_value={configured} "
            "unit=seconds",
            returncode=returncode,
        )

    async def abort_code(self, token: str, error: SyscallHandlerStepAbort) -> None:
        """End the CodeRun whose call ended it, as a failure of that code alone."""

        if token not in self._code_run_futures:
            return
        self._code_run_aborts[token] = error
        await self.cancel_code(token)

    async def cancel_code(self, token: str) -> bool:
        """Raise CancelledError inside one CodeRun only, once the process has it.

        False says its code was never sent. That answer comes without
        suspending, so a caller that then cancels the CodeRun's own scope
        keeps it unsent.
        """

        sent = self._code_run_sends.get(token)
        if sent is None:
            return False
        await sent.wait()
        if token in self._code_run_futures:
            await self._send({"type": CODE_RUN_CANCEL, "submission_token": token})
        return True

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

    def code_run_loop_block(self) -> CodeRunLoopBlock | None:
        """The CodeRun the monitor last saw holding the event loop, if any."""

        return read_code_run_loop_block(Path(self._runtime_artifacts_root))

    def fail_running_code(self, crash: BaseException) -> None:
        for future in tuple(self._code_run_futures.values()):
            if not future.done():
                future.set_exception(crash)

    async def _send_and_wait(
        self, prefix: str, msg: dict[str, Any], timeout_s: float | None = None
    ) -> dict[
        str, Any
    ]:  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
        """Send a sequenced command and wait for its reply while the sandbox lives.

        Silence is not death. The exit watcher already fails every pending
        response the moment the child exits, so a bound that expired and
        concluded death could only ever have expired on a running subprocess:
        it could not detect a death, only manufacture one. What the sandbox is
        doing during that silence is dispatching this very command inline on
        its reader loop, at a cost that scales with what the Agent
        accumulated -- a quantity no configured figure bounds.

        So the bound is an interval of tolerated silence, and reaching it asks
        rather than concludes: an exited child is dead, a child the operating
        system holds stopped is unreachable, and any other child is working.
        Only the caller's own budget ends the wait for the third.
        """
        silence_interval_s = (
            timeout_s
            if timeout_s is not None and timeout_s > 0
            else self._silence_timeout
        )
        seq_key = f"{prefix}_{next(self._seq_counter)}"
        fut: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
        self._pending_responses[seq_key] = fut
        silent_since = anyio.current_time()
        try:
            await self._send({**msg, "_seq": seq_key})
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
        """Raise unless the silent sandbox is still running.

        Returning is the statement that waiting longer is the right thing to
        do. The kill below is the only one on this path, and it follows the
        operating system reporting the process stopped, not a clock that ran
        out.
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
        if self._process_is_stopped():
            raise self._unreachable(prefix, silent_for_s=silent_for_s)
        logger.debug(
            f"[sandbox] operation={prefix!r} task_id={self._runtime_identity!r} is still "
            f"working: pid={self.pid!r} silent_for={silent_for_s:.1f}s"
        )

    async def dump_current_task_namespace(
        self, *, held_buffers: frozenset[NamespacePayloadChecksum] = frozenset()
    ) -> bytes:
        """Return the current live task namespace snapshot.

        The sandbox attaches the envelope and each out-of-band buffer; the
        returned envelope carries the buffers. A buffer whose digest is in
        ``held_buffers`` crosses as that digest.
        """

        operation = "dump_current_task_namespace"
        msg = await self._send_and_wait(
            operation,
            {
                "type": operation,
                "held_buffers": sorted(held_buffers),
                "attached_limit": self._dump_limit,
            },
        )
        normalized = _unwrap_control_response(
            task_id=self._runtime_identity,
            operation=operation,
            message=msg,
            ok_type="dump_current_task_namespace_ok",
        )
        dumped = _dumped_generation(normalized, held_buffers)
        if dumped is None:
            raise SandboxControlProtocolError(
                operation=operation,
                failure=_control_failure(
                    task_id=self._runtime_identity,
                    operation=operation,
                    reason=(
                        "control response must attach the envelope and every "
                        "buffer it lists as not held"
                    ),
                    response_type=normalized.get("type"),
                ),
            )
        envelope, buffers = dumped
        if not buffers:
            return envelope
        attached = sum(len(buffer) for buffer in buffers if isinstance(buffer, bytes))
        if len(envelope) + attached < LARGE_ATTACHMENT_BYTES:
            return _with_its_buffers(envelope, buffers)
        # Every byte is hashed and copied once.
        return await to_thread.run_sync(_with_its_buffers, envelope, buffers)

    async def restore_current_task_namespace(
        self, payload: bytes
    ) -> NamespaceRestoreLosses:
        """Restore one namespace generation and say what it lacks."""

        if payload == b"":
            raise ValueError(
                "SandboxProcess.restore_current_task_namespace: payload is empty"
            )
        operation = "restore_current_task_namespace"
        msg = await self._send_and_wait(
            operation, {"type": operation, "attachments": [payload]}
        )
        ok = _unwrap_control_response(
            task_id=self._runtime_identity,
            operation=operation,
            message=msg,
            ok_type="restore_current_task_namespace_ok",
        )
        return _RESTORE_LOSSES.validate_python(
            {name: ok[name] for name in ("unreadable", "missing_parts")}
        )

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

    def bind_python_value_repository(
        self,
        repository: PythonValueRepository,
    ) -> None:
        self._python_value_repository = repository

    async def project_syscall_reply(
        self,
        request: SandboxSyscallRequest,
        reply: SandboxSyscallReply,
    ) -> tuple[SandboxSyscallReply, tuple[bytes, ...]]:
        """The reply as the sandbox reads it, and the Python value it attaches.

        The transfer names the attachment by the call that reads it.
        """

        if str(request.name) != "operation.result.read":
            return reply, ()
        outer_outcome = reply.outcome
        if not isinstance(outer_outcome, RecordedSyscallSuccess):
            return reply, ()
        nested_outcome = _OPERATION_RESULT_ADAPTER.validate_python(
            outer_outcome.result.value
        )
        if not isinstance(nested_outcome, RecordedSyscallSuccess):
            return reply, ()
        raw_reference = nested_outcome.result.value
        if not isinstance(raw_reference, dict):
            return reply, ()
        reference_fields = frozenset(raw_reference)
        if reference_fields not in {
            frozenset({"python_value_id"}),
            frozenset({"python_value_id", "digest"}),
            frozenset({"handle_type", "identity"}),
            frozenset({"handle_type", "identity", "owner_context_id", "owner_run_id"}),
        }:
            return reply, ()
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
        transfer = PythonValueTransfer(shared_memory_uid=str(request.operation_id))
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
        return reply.model_copy(update={"outcome": projected_outer}), (value.payload,)

    def set_syscall_handler(self, handler: OnSyscallCallback | None) -> None:
        """Set (or clear) the syscall callback invoked for each sandbox syscall_request."""
        self._on_syscall = handler

    def bind_code_handlers(
        self, place: CallPlace, tell_task_failure: TellTaskFailure
    ) -> None:
        """Route calls and task failures to the resident Context's scheduler."""

        self._call_place = place
        self._tell_task_failure = tell_task_failure

    # ── Internal: message dispatch ─────────────────────────────────────────────

    def _dispatch_message(
        self, msg: dict[str, Any]
    ) -> None:  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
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

    async def _exit_watcher(self) -> None:
        """Crash all pending futures immediately when the subprocess exits unexpectedly.

        Process exit is the sole subprocess-loss signal for every owned waiter.
        """
        await exit_watcher(self, SandboxCrashError)

    # ── Send to subprocess ─────────────────────────────────────────────────────

    def _process_is_stopped(self) -> bool:
        """Whether the operating system holds the sandbox's Python stopped."""

        view = self._bootstrap_view
        return view is not None and process_identity_is_stopped(view.sender)

    def _unreachable(
        self, operation: str, *, silent_for_s: float
    ) -> SandboxUnreachable:
        """End a process that stays stopped, and every CodeRun it held."""

        self.kill_process(reason=f"{operation}_process_stopped")
        unreachable = SandboxUnreachable(
            f"SandboxProcess: operation={operation!r} "
            f"task_id={self._runtime_identity!r} the sandbox subprocess exists but "
            f"is stopped and answers nothing; pid={self.pid!r} "
            f"silent_for={silent_for_s:.1f}s"
        )
        self.fail_running_code(unreachable)
        return unreachable

    async def _require_running_process(self, operation: str) -> None:
        """Allow a stopped process the tolerated silence to continue in."""

        if not self._process_is_stopped():
            return
        with anyio.move_on_after(self._silence_timeout):
            while self._process_is_stopped():
                await anyio.sleep(_STOPPED_PROCESS_POLL_SECONDS)
            return
        raise self._unreachable(operation, silent_for_s=self._silence_timeout)

    async def _send(
        self,
        msg: dict[str, Any],
    ) -> None:  # Type-boundary rationale: sandbox message; schema defined by sandbox subprocess protocol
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
        await self._require_running_process(str(msg.get("type")))
        try:
            await self._send_while_reachable(msg)
        except SandboxChannelClosed as closed:
            self._end_unreachable_process()
            returncode = await self._confirmed_returncode()
            raise (
                self.cpu_ceiling_crash(returncode)
                or self.refused_message_crash(returncode)
                or SandboxCrashError(
                    "SandboxProcess._send: the sandbox subprocess ended before it "
                    f"could accept work; task_id={self._runtime_identity!r} "
                    f"message_type={msg.get('type')!r} returncode={returncode!r}",
                    returncode=returncode,
                )
            ) from closed

    async def _send_while_reachable(self, msg: ChannelMessage) -> None:
        """Queue one command, asking about a sandbox that leaves the queue full."""

        sending = asyncio.ensure_future(send(self, msg))
        waiting_since = anyio.current_time()
        try:
            while not sending.done():
                await asyncio.wait({sending}, timeout=self._silence_timeout or None)
                if not sending.done():
                    self._require_sandbox_reachable(
                        prefix=str(msg.get("type")),
                        silent_for_s=anyio.current_time() - waiting_since,
                    )
            sending.result()
        finally:
            sending.cancel()

    async def _confirmed_returncode(self) -> int | None:
        if self._bootstrap is None:
            return None
        try:
            return await self._bootstrap.wait()
        except ProcessBrokerLost:
            return None
