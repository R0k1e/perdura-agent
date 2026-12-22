from __future__ import annotations

import asyncio
import os
import queue
import resource
import secrets
import threading
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import IO, Any, Protocol, overload

from perdura.abi.execution.file_content_capture import (
    DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES,
    FileContentCapture,
    capture_file_content,
)
from perdura.abi.execution.file_read_capture import (
    CapturedFileRead,
    CapturedSourceReads,
)
from perdura.abi.execution.file_write_capture import (
    CapturedFileWrite,
    GroundedWriteGrant,
    WriteContentCaptureStatus,
)
from perdura.abi.execution.namespace import ITaskExecutionNamespace
from perdura.abi.execution.show_operations import SHOW_OPERATIONS
from perdura.abi.execution.source_version import (
    SourceRead,
    SourceVersion,
    SourceVersionKind,
    bounded_reads,
)
from perdura.abi.execution.tool_outcome import ToolOutcomeReport
from perdura.abi.execution.workdir_snapshot import WorkdirSnapshotDelta
from perdura.abi.json import JsonValue
from perdura.abi.tool.effect import ToolEffect
from perdura.infra.runtime.sandbox.read_capture import capture_file_read
from perdura.infra.runtime.sandbox.step_verdict import RecordedStepVerdict
from perdura.infra.runtime.sandbox.syscall_bus import (
    send_tool_outcome_report as _dispatch_tool_outcome_report,
)
from perdura.infra.runtime.sandbox.syscall_bus import write_msg as _dispatch_write_msg
from perdura.infra.runtime.sandbox.workdir_traversal import (
    WorkdirSnapshot,
    walk_workdir,
    workdir_snapshot_delta,
)
from perdura.kernel.execution.termination import (
    CORE_DUMP_SYSCALL_HISTORY,
    RecordedSyscall,
)
from perdura.primitive.hash import sha256_hex
from perdura.primitive.identities import (
    ContextId,
    OperationId,
    RunId,
    StepId,
    StepSeq,
)
from perdura.primitive.operation_identity import (
    FIRST_SANDBOX_OPERATION_ORDINAL,
    derive_operation_id,
)


def _require_tool_name(tool_name: str) -> str:
    """Return the stable tool name recorded for this invocation."""
    if not tool_name:
        raise ValueError("tool call must have a non-empty tool name")
    return tool_name


def _tracked_source_line(current_line: int) -> int | None:
    """Return the tracked Agent line, or None before any statement ran.

    `current_line` stays 0 until `__track_line__` fires, so a Step with no
    tracked code reports absence rather than line zero.
    """
    if current_line <= 0:
        return None
    return current_line


@dataclass(frozen=True)
class _ToolInvocation:
    """Immutable coroutine-local identity for one visible Tool invocation."""

    invocation_key: str
    tool_name: str
    # The declared effect of the visible tool or Handle method this scope is.
    effect: ToolEffect | None
    parent_invocation_key: str | None
    # Snapshotted at scope entry, never read at completion: the line cursor
    # advances for every top-level statement, so a call that outlives its own
    # statement would otherwise record a later one.
    source_line: int | None


class _CaptureSuppression(threading.local):
    """Whether the current thread is inside one of the runtime's own file calls.

    Those calls set it, run and restore it without giving up their thread, so a
    thread is the whole scope. Another thread's call must neither hide what Agent
    code does here nor put its own earlier value back over this one. A context
    variable would be copied into a task that Agent code creates during such a
    call, as a path's own `__fspath__` can, and stay set there for good.
    """

    active: bool = False


class FileCheck(Protocol):
    def __call__(
        self,
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        *,
        is_write: bool,
    ) -> None: ...


@dataclass
class SubmissionScope:
    """The state of one running submission: a legacy Step or one CodeRun.

    Several CodeRuns share one process and one namespace. Each runs in its
    own asyncio context, where `CURRENT_SUBMISSION_SCOPE` names its scope, so
    its identity, output, operation ordinals and capture ledgers stay its own
    while the process-wide context reads them by their usual names.
    """

    # The CodeRun this scope runs, when it runs one; opaque to this module.
    code_run: object | None = None
    # That CodeRun's id, which a core dump written while it runs names.
    code_run_id: str | None = None
    namespace_reads: set[str] = field(default_factory=set)
    # Refuses the paths this CodeRun may not reach though its process may.
    file_limit: FileCheck | None = None
    # What the CodeRun awaits right now, for its stop point.
    waiting_for: str | None = None
    current_step_id: StepId | None = None
    current_step_index: StepSeq | None = None
    recent_syscalls: deque[RecordedSyscall] = field(
        default_factory=lambda: deque(maxlen=CORE_DUMP_SYSCALL_HISTORY)
    )
    """The most recent syscalls this Step issued, retained for a core dump."""
    step_verdict: RecordedStepVerdict | None = None
    """How this Step said it ends, recorded outside the Agent namespace.

    Both `return` and suspend() unwind through a BaseException the Agent may
    legally catch, so neither verdict can travel by the raise alone.
    A body that ends normally with this set ends the way it says here.
    """
    step_assert_executed: bool = False
    step_show_operations: int = 0
    """How many show operations this Step has issued to the Host so far."""
    current_deadline_at: float | None = None
    current_kill_at: float | None = None
    """When the Host stops waiting for this block's result and kills the process."""
    deadline_stop_armed: bool = False
    """Whether the block's own code is running under its compute deadline."""
    deadline_stop_pending: bool = False
    """A stop that reached the runtime's own frames and waits for a safe point."""
    _step_operation_ordinal: int = 0
    _step_invocation_ordinal: int = 0
    exec_result_sent: bool = False
    """Whether the exec command being run has already sent its one exec_result."""
    current_output_buf: Any = None
    _step_tool_calls: list[dict[str, Any]] = field(default_factory=list)
    _step_variable_set_count: int = 0
    _step_variable_delete_count: int = 0
    _step_variable_touched_names: set[str] = field(default_factory=set)
    # (user_cpu_s, system_cpu_s, max_rss_kb) sampled when the Step began, so the
    # emitted CPU figures are this Step's cost rather than the process total.
    _step_rusage_baseline: tuple[float, float, int] | None = None
    current_line: int = 0
    in_agent_exec: bool = False
    """True only while evaluating agent-authored code for the current step.

    Sandbox infrastructure and C extensions run in the same subprocess; patches
    consult this flag to tell agent code from infrastructure.
    """
    trace_context: str | None = None
    """W3C traceparent for the host span that dispatched the current step.

    Injected by the host into the ``exec`` message (SandboxProcess.exec_step)
    and threaded onto every syscall_request this step emits, so the host can
    parent the syscall-handling span under the originating task trace instead
    of starting an orphaned root span.
    """
    _step_file_writes: list[CapturedFileWrite] = field(default_factory=list)
    """Whole-file write-capture ledger for the current Step.

    Populated by the `_sandboxed_*` write interceptors in
    `perdura.infra.runtime.sandbox.patches`, flushed with the Step's `exec_result`
    -- no per-write IPC round trip -- and landed Host-side in the existing
    Operation authority -- never a second ledger. An entry already
    resolved may instead cross earlier, riding an outgoing `syscall_request`
    (`take_resolved_writes_for_early_carry`); `resolved_step_file_writes`
    excludes any entry already carried that way, so an entry crosses exactly
    once regardless of which path it takes.
    """
    _carried_write_operation_ids: set[OperationId] = field(default_factory=set)
    """Operation ids of resolved writes already surfaced by
    `take_resolved_writes_for_early_carry` this Step, so a later
    call in the same Step never resends one, and `resolved_step_file_writes`
    never re-flushes one at Step end -- each entry crosses the sandbox-to-Host
    boundary exactly once.
    """
    _pending_write_index: dict[str, int] = field(default_factory=dict)
    """Ledger position of each path's one still-pending write this Step.

    A new write to a path settles that path's pending entry, so at most one
    per path is pending; finding it by path keeps each write's cost
    independent of how many writes the Step already made.
    """
    _uncarried_resolved_writes: list[int] = field(default_factory=list)
    """Ledger positions resolved since the last early carry, not yet offered.

    `take_resolved_writes_for_early_carry` offers exactly these, so an
    outgoing syscall costs what was resolved since the previous one rather
    than a walk of the whole Step ledger.
    """
    _step_file_reads: list[CapturedFileRead] = field(default_factory=list)
    """Read-operation-capture ledger (path, content hash, byte size) for the
    current Step.

    Populated by the `_sandboxed_*` read interceptors in
    `perdura.infra.runtime.sandbox.patches`, flushed exactly once with the Step's
    `exec_result` alongside `_step_file_writes` -- no per-read IPC round trip
    -- and landed Host-side in the existing Operation authority through
    `_FILE_READ_OPS`, the write-capture design applied to the read
    direction. Never a second ledger.
    """
    _source_digests: dict[str, str] = field(default_factory=dict)
    """What this code last knew of each source file it read: its digest.

    A later write by the same code moves it on, so acting on a file this code
    itself rewrote is not acting on an old version.
    """
    _unreported_reads: list[tuple[str, str]] = field(default_factory=list)
    """The (path, digest) versions the Host has not been told of yet."""
    _step_workdir_delta: WorkdirSnapshotDelta | None = None
    """This Step's delta, computed at most once however many times it is read.

    `resolved_step_workdir_delta()` is called from whichever `exec_result`
    emitter this Step reaches, and the traversal it performs also advances
    `_previous_workdir_snapshot`. Computing it twice would return an empty
    second delta, so the first call's answer is the Step's answer.
    """
    _current_source_code: str | None = None


CURRENT_SUBMISSION_SCOPE: ContextVar[SubmissionScope | None] = ContextVar(
    "perdura_submission_scope", default=None
)


class _Scoped[T]:
    """A process-context attribute that belongs to the current submission."""

    def __set_name__(self, owner: type, name: str) -> None:
        self._name = name

    @overload
    def __get__(self, obj: None, owner: type | None = None) -> _Scoped[T]: ...
    @overload
    def __get__(self, obj: SandboxProcessContext, owner: type | None = None) -> T: ...
    def __get__(
        self, obj: SandboxProcessContext | None, owner: type | None = None
    ) -> T | _Scoped[T]:
        if obj is None:
            return self
        value: T = getattr(obj.submission_scope(), self._name)
        return value

    def __set__(self, obj: SandboxProcessContext, value: T) -> None:
        setattr(obj.submission_scope(), self._name, value)


@dataclass
class SandboxSubprocessResources:
    """Sandbox subprocess-owned resources only."""

    patch: dict[
        str, Any
    ]  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
    workdir: str
    context_id: ContextId
    run_id: RunId | None
    runtime_identity: str
    ipc_capability: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    blob_namespace: str = field(default_factory=lambda: secrets.token_urlsafe(16))
    private_root: str = ""
    runtime_artifacts_root: str = ""
    media_inputs_root: str = ""

    cmd_dealer_socket: Any = None
    pub_socket: Any = None
    write_queue: queue.SimpleQueue[list[bytes] | None] | None = None
    pending_syscalls: dict[str, asyncio.Future[Any]] = field(default_factory=dict)
    # The owner of every running CodeRun, created on the first CodeRun.
    code_run_host: object | None = None
    # The CodeRun that settled last. A namespace commit after a settlement
    # attributes a new or changed function to it.
    last_settled_code_run: StepId | None = None
    # One sequence for every message this process sends, across concurrent
    # submissions, so the Host orders a result after the calls before it.
    _execution_message_sequence: int = 0
    exec_task: asyncio.Task[None] | None = None
    step_timeout: float | None = None
    _tool_invocation: ContextVar[_ToolInvocation | None] = field(
        default_factory=lambda: ContextVar(
            "perdura_tool_invocation",
            default=None,
        ),
        repr=False,
        compare=False,
    )

    namespace_ref: ITaskExecutionNamespace | None = None
    _grounded_write_grants: dict[str, set[str]] = field(default_factory=dict)
    _grounded_write_authority_configured: bool = False
    _active_work_item_ids: set[str] = field(default_factory=set)
    _active_work_item_ids_configured: bool = False
    _previous_workdir_snapshot: WorkdirSnapshot | None = None
    """The workdir as the previous Step's own closing traversal left it.

    The second half of the write receipt's data source, beside
    `_step_file_writes`: the ledger sees content but only for a write that
    crossed a patched Python name, and this sees a shell-written file as a
    path and a size. It lives here, in the residency, and nowhere durable --
    the receipt adds no persistent authority, so a replaced residency simply
    has no previous snapshot and the first Step after it says its snapshot
    side is unavailable rather than reporting the whole workdir as new.
    """
    _real_open_for_write_capture: Callable[..., IO[bytes]] | None = None
    _real_stat_for_write_capture: Callable[[str], os.stat_result] | None = None
    _write_capture_threshold_bytes: int = DEFAULT_WRITE_CAPTURE_THRESHOLD_BYTES
    runtime_code_roots: tuple[str, ...] = ()
    """The interpreter, its packages and the Runtime's own files.

    Importing a module opens files here, and none of them is a source an
    Agent's conclusion rests on.
    """
    owns_plugin_file: Callable[[str], bool] | None = None
    """Whether a path belongs to a loaded Plugin package; bound with the tools.

    This module starts before a temporary directory can be written, which the
    package loader needs, so the loader is not imported here.
    """
    _capture_suppression: _CaptureSuppression = field(
        default_factory=_CaptureSuppression, repr=False, compare=False
    )
    """Active only while this thread runs one of the runtime's own file calls:
    a path being resolved or checked, or `_sandboxed_rmtree`'s real removal.

    `shutil.rmtree`'s own implementation removes each file and the directory
    itself through `os.unlink`/`os.rmdir` -- already-patched names -- so
    without this guard one Agent `shutil.rmtree()` call would ledger once for
    the tree (accurate, using the caller's own top-level path) and again,
    redundantly and sometimes with an fd-relative path this checker cannot
    resolve, for every file and subdirectory rmtree removes internally.
    """


# One report names this many file versions; more are counted without a version.
SOURCE_READS_PER_REPORT = 1000


def build_invocation_key(*, step_id: str, invocation_ordinal: int) -> str:
    return sha256_hex(f"step_id={step_id}\ninvocation_ordinal={invocation_ordinal}")


@dataclass
class SandboxProcessContext(SandboxSubprocessResources):
    """Execution context for one sandbox subprocess plus its active task session."""

    _process_scope: SubmissionScope = field(default_factory=lambda: SubmissionScope())

    current_step_id = _Scoped[StepId | None]()
    code_run_id = _Scoped[str | None]()
    current_step_index = _Scoped[StepSeq | None]()
    recent_syscalls = _Scoped[deque[RecordedSyscall]]()
    step_verdict = _Scoped[RecordedStepVerdict | None]()
    step_assert_executed = _Scoped[bool]()
    step_show_operations = _Scoped[int]()
    current_deadline_at = _Scoped[float | None]()
    current_kill_at = _Scoped[float | None]()
    deadline_stop_armed = _Scoped[bool]()
    deadline_stop_pending = _Scoped[bool]()
    _step_operation_ordinal = _Scoped[int]()
    _step_invocation_ordinal = _Scoped[int]()
    exec_result_sent = _Scoped[bool]()
    current_output_buf = _Scoped[Any]()
    _step_tool_calls = _Scoped[list[dict[str, Any]]]()
    _step_variable_set_count = _Scoped[int]()
    _step_variable_delete_count = _Scoped[int]()
    _step_variable_touched_names = _Scoped[set[str]]()
    _step_rusage_baseline = _Scoped[tuple[float, float, int] | None]()
    current_line = _Scoped[int]()
    in_agent_exec = _Scoped[bool]()
    trace_context = _Scoped[str | None]()
    _step_file_writes = _Scoped[list[CapturedFileWrite]]()
    _carried_write_operation_ids = _Scoped[set[OperationId]]()
    _pending_write_index = _Scoped[dict[str, int]]()
    _uncarried_resolved_writes = _Scoped[list[int]]()
    _step_file_reads = _Scoped[list[CapturedFileRead]]()
    _source_digests = _Scoped[dict[str, str]]()
    _unreported_reads = _Scoped[list[tuple[str, str]]]()
    _step_workdir_delta = _Scoped[WorkdirSnapshotDelta | None]()
    _current_source_code = _Scoped[str | None]()

    def submission_scope(self) -> SubmissionScope:
        """The running submission's scope, or the process's own outside one."""

        scope = CURRENT_SUBMISSION_SCOPE.get()
        return self._process_scope if scope is None else scope

    def write_msg(
        self, msg: dict[str, Any]
    ) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        """Enqueue a message for delivery to the parent process via ZMQ PUSH.

        Delegates to the syscall bus's dispatch (single authoritative
        implementation); exists as a bound method so kernel task-namespace
        code (kernel.task.sandbox_process_port.ISandboxProcessContext) can
        depend on the structural port instead of importing the syscall bus
        module directly.
        """
        _dispatch_write_msg(self, msg)

    def begin_step_identity(
        self,
        *,
        step_id: StepId,
        step_index: StepSeq,
        first_operation_ordinal: int,
    ) -> None:
        if str(step_id).strip() == "":
            raise ValueError(
                "SandboxProcessContext.begin_step_identity: expected non-empty StepId"
            )
        if type(step_index) is not int or step_index < 0:
            raise ValueError(
                "SandboxProcessContext.begin_step_identity: expected a non-negative "
                f"StepSeq; actual={step_index!r} step_id={str(step_id)!r}"
            )
        if (
            type(first_operation_ordinal) is not int
            or first_operation_ordinal != FIRST_SANDBOX_OPERATION_ORDINAL
        ):
            raise ValueError(
                "SandboxProcessContext.begin_step_identity: first sandbox operation "
                "must follow the committed decision operation; "
                f"expected={FIRST_SANDBOX_OPERATION_ORDINAL} "
                f"actual={first_operation_ordinal!r}"
            )
        self.current_step_id = step_id
        self.current_step_index = step_index
        self._step_operation_ordinal = first_operation_ordinal - 1
        self._step_invocation_ordinal = 0
        self.step_verdict = None
        self.step_show_operations = 0
        self.recent_syscalls.clear()
        self._tool_invocation.set(None)

    def record_syscall_issued(self, *, name: str, operation_id: OperationId) -> None:
        """Retain one issued syscall, oldest dropped, for the core dump.

        A show operation is also counted for the Step, uncapped: the retained
        window forgets, and whether this Step showed anything must not.
        """
        if name in SHOW_OPERATIONS:
            self.step_show_operations += 1
        self.recent_syscalls.append(
            RecordedSyscall(
                name=name,
                operation_id=operation_id,
                reached_terminal_outcome=False,
            )
        )

    def record_syscall_settled(self, operation_id: OperationId) -> None:
        """Mark a retained syscall as having reached a Host-recorded outcome."""
        for position, recorded in enumerate(self.recent_syscalls):
            if recorded.operation_id != operation_id:
                continue
            self.recent_syscalls[position] = recorded.model_copy(
                update={"reached_terminal_outcome": True}
            )
            return

    def next_operation_id(self) -> OperationId:
        if self.current_step_id is None:
            raise RuntimeError(
                "SandboxProcessContext.next_operation_id() called before begin_step_identity()"
            )
        self._step_operation_ordinal += 1
        return OperationId(
            derive_operation_id(
                step_id=str(self.current_step_id),
                operation_ordinal=self._step_operation_ordinal,
            )
        )

    def next_invocation_key(self) -> str:
        if not self.current_step_id:
            raise RuntimeError(
                "SandboxProcessContext.next_invocation_key() called before begin_step_identity()"
            )
        self._step_invocation_ordinal += 1
        return build_invocation_key(
            step_id=str(self.current_step_id),
            invocation_ordinal=self._step_invocation_ordinal,
        )

    @contextmanager
    def tool_scope(
        self, tool_name: str, effect: ToolEffect | None
    ) -> Iterator[_ToolInvocation]:
        if not tool_name:
            raise ValueError("SandboxProcessContext.tool_scope: tool_name is required")
        parent = self._tool_invocation.get()
        invocation = _ToolInvocation(
            invocation_key=self.next_invocation_key(),
            tool_name=tool_name,
            effect=effect,
            parent_invocation_key=(
                parent.invocation_key if parent is not None else None
            ),
            source_line=_tracked_source_line(self.current_line),
        )
        token = self._tool_invocation.set(invocation)
        try:
            yield invocation
        finally:
            self._tool_invocation.reset(token)

    def current_tool(self) -> _ToolInvocation | None:
        return self._tool_invocation.get()

    async def report_tool_outcome(self, report: ToolOutcomeReport) -> None:
        await _dispatch_tool_outcome_report(self, report)

    def configure_write_capture(
        self,
        *,
        real_open: Callable[..., IO[bytes]],
        real_stat: Callable[[str], os.stat_result],
        threshold_bytes: int,
    ) -> None:
        """Install the pre-patch open/stat write capture reads from.

        Called once from `_install_interception_patches`, from the exact same
        `real_open`/`real_os_stat` closures the confinement checker itself was
        built from, so a capture read never re-enters a patched syscall or the
        confinement check it is auditing.
        """
        self._real_open_for_write_capture = real_open
        self._real_stat_for_write_capture = real_stat
        self._write_capture_threshold_bytes = threshold_bytes

    def configure_grounded_write_grants(
        self, grants: tuple[GroundedWriteGrant, ...]
    ) -> None:
        """Replace the current Step's pre-write path/content authority."""
        self._grounded_write_grants = {}
        self.extend_grounded_write_grants(grants)

    def extend_grounded_write_grants(
        self, grants: tuple[GroundedWriteGrant, ...]
    ) -> None:
        """Seed committed byte versions while retaining this process's live ones."""
        for grant in grants:
            self._grounded_write_grants.setdefault(grant.path, set()).add(grant.sha256)
        self._grounded_write_authority_configured = True

    def disable_grounded_write_authority(self) -> None:
        """Clear Task-step write grants for a non-Task code runtime."""
        self._grounded_write_grants = {}
        self._grounded_write_authority_configured = False
        self._active_work_item_ids.clear()
        self._active_work_item_ids_configured = False

    def configure_active_work_items(self, item_ids: tuple[str, ...]) -> None:
        """Install the live WorkItem owners present when this Step starts."""
        self._active_work_item_ids = set(item_ids)
        self._active_work_item_ids_configured = True

    def mark_work_item_started(self, item_id: str) -> None:
        if not item_id:
            raise ValueError(
                "SandboxProcessContext.mark_work_item_started: item_id is required"
            )
        if self._active_work_item_ids_configured:
            self._active_work_item_ids.add(item_id)

    def mark_work_item_terminal(self, item_id: str) -> None:
        if not item_id:
            raise ValueError(
                "SandboxProcessContext.mark_work_item_terminal: item_id is required"
            )
        if self._active_work_item_ids_configured:
            self._active_work_item_ids.discard(item_id)

    def register_grounded_write_grant(self, *, path: str, sha256: str) -> None:
        """Add one observed or written canonical byte version."""

        if not self._grounded_write_authority_configured:
            return
        if not sha256:
            return
        self._grounded_write_grants.setdefault(path, set()).add(sha256)

    def authorize_write_before_mutation(
        self,
        *,
        path: str,
        before_status: WriteContentCaptureStatus,
        before_sha256: str | None = None,
    ) -> None:
        """Refuse unknown bounded byte versions before the mutation."""
        if not self._grounded_write_authority_configured:
            return
        if before_status not in {
            WriteContentCaptureStatus.CAPTURED,
            WriteContentCaptureStatus.NOT_UTF8,
        }:
            return
        known = self._grounded_write_grants.get(os.path.realpath(path), set())
        if before_sha256 is None or before_sha256 not in known:
            raise PermissionError(
                "Write refused before any change: this Context has not read or "
                "written the file's current content. Read it with open() or "
                f"show(path=...) first, then write it; path={path!r}"
            )

    def _advance_grounded_grant(
        self,
        path: str,
        sha256: str | None,
    ) -> None:
        if sha256 is not None:
            self.register_grounded_write_grant(path=path, sha256=sha256)
            if path in self._source_digests:
                self._note_source(path, sha256)

    def _read_capturable_content(self, path: str) -> FileContentCapture:
        if (
            self._real_open_for_write_capture is None
            or self._real_stat_for_write_capture is None
        ):
            # Write capture was never configured: the interception layer
            # installs on every resolved process boundary and every
            # SandboxMode, so in
            # production this branch is unreachable once install_patches has
            # run. It stays reachable for a context built directly, outside
            # the sandbox bootstrap sequence -- most unit tests construct
            # SandboxProcessContext without calling install_patches at all.
            # Absent is the accurate fact -- there is nothing this process can
            # read.
            return FileContentCapture(status=WriteContentCaptureStatus.ABSENT)
        return capture_file_content(
            path,
            threshold_bytes=self._write_capture_threshold_bytes,
            real_open=self._real_open_for_write_capture,
            real_stat=self._real_stat_for_write_capture,
        )

    @property
    def _write_capture_suppressed(self) -> bool:
        """Whether this thread is inside one of the runtime's own file calls."""
        return self._capture_suppression.active

    @_write_capture_suppressed.setter
    def _write_capture_suppressed(self, value: bool) -> None:
        self._capture_suppression.active = value

    def write_capture_active(self) -> bool:
        """Whether the current call should ledger a captured write.

        False outside Agent-authored code, and false while `_sandboxed_rmtree`
        is running its own internal `os.unlink`/`os.rmdir` calls -- otherwise
        one Agent `shutil.rmtree()` call would ledger twice: once accurately at
        the top-level path the Agent named, and again, redundantly and
        sometimes with an fd-relative path this checker cannot resolve, for
        every file and subdirectory rmtree removes internally through the same
        patched `os.unlink`/`os.rmdir` names.
        """
        return self.in_agent_exec and not self._write_capture_suppressed

    def capture_write_before(self, path: str) -> FileContentCapture:
        """Whole-file content at `path` before a write, read once, right now."""
        return self._read_capturable_content(path)

    def _resolve_pending_entries_for_path(
        self,
        path: str,
        *,
        after_status: WriteContentCaptureStatus,
        after_text: str | None,
        after_sha256: str | None = None,
    ) -> None:
        """Finalize this path's still-pending entry with the content in hand.

        Called the moment a new write to `path` begins, using the content
        that write's own before-capture just read -- the exact bytes the
        prior pending write left behind, since nothing else can have touched
        the path between that write's close and this one's open. This is
        what keeps a truncate-then-rewrite (or any reopen of the same path
        within one Step) from getting a fabricated after-content: without
        this, a still-pending entry would otherwise only be resolved at Step
        end, sharing whatever the *last* write to that path produced.
        """
        position = self._pending_write_index.pop(path, None)
        if position is None:
            return
        self._step_file_writes[position] = self._step_file_writes[position].model_copy(
            update={
                "after_status": after_status,
                "after_text": after_text,
                "after_sha256": after_sha256,
            }
        )
        self._uncarried_resolved_writes.append(position)
        self._advance_grounded_grant(path, after_sha256)

    def resolve_pending_write_before(
        self,
        *,
        path: str,
        before_status: WriteContentCaptureStatus,
        before_text: str | None,
        before_sha256: str | None = None,
    ) -> None:
        """Settle a prior same-Step open before authorizing this mutation."""
        self._resolve_pending_entries_for_path(
            path,
            after_status=before_status,
            after_text=before_text,
            after_sha256=before_sha256,
        )

    def record_pending_write(
        self,
        *,
        op_name: str,
        path: str,
        before_status: WriteContentCaptureStatus,
        before_text: str | None,
        before_sha256: str | None = None,
    ) -> OperationId:
        """Ledger a write whose after-content is not yet known (open()/os.open()).

        `before_status`/`before_text` is this path's content right now, which
        is also exactly what any still-pending entry for this same path left
        behind -- so that entry is resolved with it first. Whatever remains
        pending is resolved once, at Step end, by `resolved_step_file_writes()`.
        """
        self._resolve_pending_entries_for_path(
            path,
            after_status=before_status,
            after_text=before_text,
            after_sha256=before_sha256,
        )
        operation_id = self.next_operation_id()
        self._pending_write_index[path] = len(self._step_file_writes)
        self._step_file_writes.append(
            CapturedFileWrite(
                operation_id=operation_id,
                op_name=op_name,
                path=path,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
                after_status=None,
                after_text=None,
            )
        )
        return operation_id

    def record_completed_write(
        self,
        *,
        op_name: str,
        path: str,
        before_status: WriteContentCaptureStatus,
        before_text: str | None,
        before_sha256: str | None = None,
        after_status: WriteContentCaptureStatus,
        after_text: str | None,
        after_sha256: str | None = None,
    ) -> OperationId:
        """Ledger a write whose effect is already fully known (unlink/rename/…).

        `before_status`/`before_text` is this path's content right now, the
        same resolution a still-pending entry for this path is due.
        """
        self._resolve_pending_entries_for_path(
            path,
            after_status=before_status,
            after_text=before_text,
            after_sha256=before_sha256,
        )
        operation_id = self.next_operation_id()
        self._uncarried_resolved_writes.append(len(self._step_file_writes))
        self._step_file_writes.append(
            CapturedFileWrite(
                operation_id=operation_id,
                op_name=op_name,
                path=path,
                before_status=before_status,
                before_text=before_text,
                before_sha256=before_sha256,
                after_status=after_status,
                after_text=after_text,
                after_sha256=after_sha256,
            )
        )
        self._advance_grounded_grant(path, after_sha256)
        return operation_id

    def begin_step_file_ledger(self) -> None:
        """Empty the write-capture ledger and its indexes for a new Step."""

        self._step_file_writes = []
        self._carried_write_operation_ids = set()
        self._pending_write_index = {}
        self._uncarried_resolved_writes = []
        self._source_digests = {}
        self._unreported_reads = []

    def resolved_step_file_writes(self) -> list[dict[str, Any]]:
        """Finalize any still-open write and return the whole Step ledger, JSON-safe.

        A path written more than once in this Step is already resolved as
        each next write to it began (`_resolve_pending_entries_for_path`), so
        at most one entry per path can still be pending here -- the last
        write to a path this Step never reopened. Each is read once, right
        now, then this Step's whole ledger is serialized for the
        `exec_result` wire message. Safe to call more than once:
        already-resolved entries are left untouched and re-resolution never
        re-reads a path.

        An entry already surfaced by `take_resolved_writes_for_early_carry`
        is excluded from the returned list -- it already crossed,
        durably, on an earlier message, and the Host-side reducer that lands
        an `exec_result` write in the Operation authority requires each
        operation id to arrive exactly once; re-sending it here would not be
        a harmless duplicate, it would raise. `_advance_grounded_grant` still
        runs for every entry, carried or not: that is purely local
        sandbox-side bookkeeping, unrelated to what crosses to the Host.
        """
        finalized: list[CapturedFileWrite] = []
        for entry in self._step_file_writes:
            if entry.resolved():
                finalized.append(entry)
                continue
            captured = self._read_capturable_content(entry.path)
            after_status, after_text, after_sha256 = (
                captured.status,
                captured.text,
                captured.sha256,
            )
            finalized.append(
                entry.model_copy(
                    update={
                        "after_status": after_status,
                        "after_text": after_text,
                        "after_sha256": after_sha256,
                    }
                )
            )
        self._step_file_writes = finalized
        self._pending_write_index.clear()
        for entry in finalized:
            self._advance_grounded_grant(
                entry.path,
                entry.after_sha256,
            )
        return [
            entry.model_dump(mode="json")
            for entry in finalized
            if entry.operation_id not in self._carried_write_operation_ids
        ]

    def take_resolved_writes_for_early_carry(self) -> list[dict[str, Any]]:
        """Already-resolved writes not yet carried out of this Step, JSON-safe.

        Only an entry whose after-content is already known is
        eligible -- a still-pending entry (`not entry.resolved()`) is never
        carried early, and is left for `resolved_step_file_writes`'s ordinary
        once-per-Step finalization exactly as before. Does not read, resolve,
        or otherwise mutate `_step_file_writes`; it only marks which already-
        resolved entries have now been offered for early carry, so a later
        call in the same Step -- and the eventual `resolved_step_file_writes`
        call at Step end -- never re-sends the same entry.
        """
        positions = sorted(self._uncarried_resolved_writes)
        self._uncarried_resolved_writes.clear()
        newly_carried = [
            entry
            for entry in (self._step_file_writes[position] for position in positions)
            if entry.resolved()
            and entry.operation_id not in self._carried_write_operation_ids
        ]
        for entry in newly_carried:
            self._carried_write_operation_ids.add(entry.operation_id)
        return [entry.model_dump(mode="json") for entry in newly_carried]

    def read_capture_active(self) -> bool:
        """Whether the current call should ledger a captured read.

        Same gate `write_capture_active` already uses: true only for
        unsuppressed Agent-authored code. Reads never trigger
        `_sandboxed_rmtree`'s own internal bookkeeping, so there is no
        read-specific suppression case -- the identical
        `in_agent_exec`/`_write_capture_suppressed` check applies unchanged.
        """
        return self.write_capture_active()

    def capture_read_content(self, path: str) -> tuple[str, int] | None:
        """Whole-file bytes at `path`: (sha256 hex digest, byte size), read once.

        Reuses the exact same pre-patch `open` reference write capture
        already configured via `configure_write_capture` -- reading needs
        nothing write capture does not already provide, and configuring it a
        second time would be a second source of truth for "the real open"
        pointing at the same function. Returns `None` only when capture was
        never configured -- the interception layer installs on every resolved
        process boundary and every SandboxMode, so in production this
        is unreachable once install_patches has run; it stays reachable for a
        context built directly, outside the sandbox bootstrap sequence.
        """
        if self._real_open_for_write_capture is None:
            return None
        return capture_file_read(path, real_open=self._real_open_for_write_capture)

    def record_captured_read(
        self,
        *,
        op_name: str,
        path: str,
        content_hash: str,
        byte_size: int,
    ) -> OperationId:
        """Ledger one completed read.

        Unlike a write, a read's whole record is known the moment it is
        taken -- there is no after-state to wait for -- so this ledgers
        directly, with no pending/resolution step and no Step-end
        finalization pass.
        """
        operation_id = self.next_operation_id()
        self._step_file_reads.append(
            CapturedFileRead(
                operation_id=operation_id,
                op_name=op_name,
                path=path,
                content_hash=content_hash,
                byte_size=byte_size,
            )
        )
        self.register_grounded_write_grant(path=path, sha256=content_hash)
        if self._is_source_file(path):
            self._note_source(path, content_hash)
        return operation_id

    def _note_source(self, path: str, digest: str) -> None:
        if self._source_digests.get(path) != digest:
            self._source_digests[path] = digest
            self._unreported_reads.append((path, digest))

    def _is_source_file(self, path: str) -> bool:
        """Whether reading this file reads a source, not the Runtime's own code."""

        return (
            "__pycache__" not in path.split(os.sep)
            and not any(
                path == root or path.startswith(root + os.sep)
                for root in self.runtime_code_roots
            )
            and not (self.owns_plugin_file is not None and self.owns_plugin_file(path))
        )

    def take_source_reads(self) -> CapturedSourceReads | None:
        """The file versions read since the last report, as one record."""

        if not self._unreported_reads:
            return None
        reads = tuple(
            SourceRead(
                source=path,
                version=SourceVersion(kind=SourceVersionKind.DIGEST, value=digest),
            )
            for path, digest in self._unreported_reads
        )
        self._unreported_reads = []
        return CapturedSourceReads(
            operation_id=self.next_operation_id(),
            reads=bounded_reads(reads, SOURCE_READS_PER_REPORT),
        )

    def settle_written_sources(self, references: tuple[str, ...]) -> None:
        """Note what each referenced file this code wrote holds now.

        A call that rests on such a file is compared with this version, so it
        must cross with that call rather than when the code ends.
        """

        written = {entry.path for entry in self._step_file_writes}
        for path in written.intersection(references):
            pending = path in self._pending_write_index
            if pending:
                captured = self._read_capturable_content(path)
                self._resolve_pending_entries_for_path(
                    path,
                    after_status=captured.status,
                    after_text=captured.text,
                    after_sha256=captured.sha256,
                )
            if pending or path not in self._source_digests:
                with suppress(OSError):
                    content = self.capture_read_content(path)
                    if content is not None:
                        self._note_source(path, content[0])

    def resolved_step_file_reads(self) -> list[dict[str, Any]]:
        """This Step's whole read-capture ledger, JSON-safe, flushed once.

        Named to parallel `resolved_step_file_writes()` even though nothing
        here needs resolving: every entry is already complete the moment it
        is ledgered.
        """
        return [entry.model_dump(mode="json") for entry in self._step_file_reads]

    def resolved_step_workdir_delta(self) -> dict[str, Any]:
        """Traverse the workdir once and say what changed since the last Step.

        One pass, inline with this Step's exit -- not a watch. There is no
        inotify instance, no watch descriptor, no polling loop and no
        background thread here, and nothing of this survives between Steps
        except the snapshot value the pass leaves behind for the next one.

        Idempotent within a Step: the traversal advances the stored snapshot,
        so a second call would compare the workdir against itself and report
        nothing. `_prepare_step_runtime` clears the cache per Step.

        The root is resolved because every path the interception layer records
        has been through `os.path.realpath`, and on a host whose temporary
        root is a symlink (macOS `/tmp` -> `/private/tmp`) an unresolved
        workdir would match none of them, so the receipt's consumer would
        find the whole capture side outside the workspace and report nothing
        at all.
        """

        if self._step_workdir_delta is None:
            root = os.path.realpath(self.workdir) if self.workdir else ""
            current = walk_workdir(root)
            delta = workdir_snapshot_delta(
                root=root,
                previous=self._previous_workdir_snapshot,
                current=current,
            )
            self._step_workdir_delta = delta
            self._previous_workdir_snapshot = current
        else:
            delta = self._step_workdir_delta
        return delta.model_dump(mode="json")

    def append_tool_call(
        self,
        *,
        invocation: _ToolInvocation,
        args: object,
        result: JsonValue,
        duration_ms: float,
        error: str | None,
    ) -> None:
        """Record one visible Tool call's own facts for this Step's audit.

        ``result`` arrives already projected and redacted by the invocation
        boundary, which is the single place a Tool outcome becomes Agent-visible
        JSON; recording it a second way here would let the audit and the
        control plane describe one call differently.
        """

        full_tool_name = _require_tool_name(invocation.tool_name)
        self._step_tool_calls.append(
            {
                "tool_name": full_tool_name,
                "invocation_key": invocation.invocation_key,
                "parent_invocation_key": invocation.parent_invocation_key,
                "source_line": invocation.source_line,
                "args": args,
                "result": result,
                "duration_ms": duration_ms,
                "error": error,
            }
        )


__all__ = [
    "CURRENT_SUBMISSION_SCOPE",
    "SandboxProcessContext",
    "SandboxSubprocessResources",
    "SubmissionScope",
    "build_invocation_key",
]


def resource_usage_snapshot() -> tuple[float, float, int]:
    """Return (user_cpu_s, system_cpu_s, max_rss_kb) for this sandbox process."""
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return (usage.ru_utime, usage.ru_stime, usage.ru_maxrss)


def step_resource_usage(ctx: SandboxProcessContext) -> dict[str, float]:
    """Return this Step's CPU cost and the process memory peak.

    CPU is a delta against the baseline taken when the Step began, because the
    counters are process-wide and cumulative. Peak RSS is not resettable, so it
    is reported as the process high-water mark rather than a per-Step figure.
    """
    baseline = ctx._step_rusage_baseline
    user_cpu_s, system_cpu_s, max_rss_kb = resource_usage_snapshot()
    if baseline is None:
        return {"max_rss_kb": float(max_rss_kb)}
    return {
        "user_cpu_ms": (user_cpu_s - baseline[0]) * 1000,
        "system_cpu_ms": (system_cpu_s - baseline[1]) * 1000,
        "max_rss_kb": float(max_rss_kb),
    }
