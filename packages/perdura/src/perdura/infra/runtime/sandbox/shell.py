"""Async persistent bash session used by ShellSessionHandle."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import subprocess as _subprocess
import sys
import tempfile
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import psutil
from anyio import CancelScope
from anyio.to_thread import run_sync
from loguru import logger
from perdura.abi.execution.network import (
    NetworkDestinationRequirement,
    NetworkEgressPort,
)
from perdura.abi.execution.process_environment import (
    HostExecutionPolicy,
    HostExecutionSnapshot,
    require_caller_environment_names,
)
from perdura.abi.execution.task_environment import CapturedTaskDotenv
from perdura.abi.plugin.permission_refusal import PermissionRefusal
from perdura.abi.plugin.shell_runtime import (
    ShellCancelOutcome,
    ShellCommandOutlivedItsEnd,
    ShellReleaseFence,
    ShellRunningAs,
    ShellSessionEndedItself,
)
from perdura.abi.tool.results import (
    ShellExecutionInterval,
    ShellOutput,
    ShellResult,
    ShellStream,
)
from perdura.infra.process.descriptor_tokens import descriptor_token
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
    wait_for_process_identity_exit,
)
from perdura.infra.runtime.sandbox.native_seccomp import native_seccomp_launch
from perdura.infra.runtime.sandbox.network_egress import TaskEgressAuthority
from perdura.infra.runtime.sandbox.platform_caps import process_cwd
from perdura.infra.runtime.sandbox.process_env import build_task_process_environment
from perdura.infra.runtime.sandbox.shell_output import (
    LineSplitter,
    ShellOutputCapture,
)
from perdura.infra.runtime.sandbox.task_session_namespaces import (
    NO_TASK_SESSION_NAMESPACES,
    TaskSessionNamespaces,
)
from perdura.primitive.identities import OccurredAt

# Descriptors 98 and 99 keep the pipes this bash was started with, so the lines
# that frame an invocation reach the Host whatever a sourced script does to
# descriptors 1 and 2. SIGUSR1 is how an invocation's own reader asks this
# bash to end it; outside an invocation it does nothing.
_SHELL_INIT = (
    "exit() { __perdura_exit_code__=${1:-0}; return ${__perdura_exit_code__}; }\n"
    "export -f exit\n"
    "exec 98>&1 99>&2\n"
    "trap ':' USR1\n"
)

# macOS only: bash is started with the number of its fork gate as its one
# argument. The gate moves to 96 before 98 and 99 are taken, because the number
# the process broker gave it can be any of them.
_FORK_GATE_INIT = '[ "$1" = 96 ] || eval "exec 96<&$1 $1<&-"\nshift\n'

# Builtins that run the caller's own code in the bash that runs them.
_RUNS_SESSION_CODE = frozenset({"source", ".", "eval"})

# What a framing line says after the invocation's own token.
_STARTED_AS_PROCESS_GROUP = " start job"
_STARTED_IN_SESSION_SHELL = " start fg"
_STARTED = " start"
_STOPPING = " stopping "
_ENDED = " end"
# The exit line of a process group this bash killed because it was asked to.
_ENDED_ON_REQUEST = "ended"

# What the runtime, not the caller, decides about a Shell session process. The
# C locale is asserted above every overlay so libc errno text stays parseable
# for boundary-violation detection regardless of what a `.env` carries.
_SHELL_RUNTIME_ENV: dict[str, str | None] = {
    "TERM": "xterm-256color",
    "LC_ALL": "C",
}

_READ_CHUNK_BYTES = 65536

# How long a cancel waits for the session to say a command started, and then
# that its process group is gone. Both are answered by this bash within
# milliseconds; a session that does not answer is reported, not waited on.
_CONTROL_WAIT_SECONDS = 10.0
_CLOSE_BUDGET_SECONDS = 10.0
_TERM_GRACE_SECONDS = 1
_REAP_SECONDS = 4.0


@contextmanager
def _fork_gate() -> Iterator[tuple[int, ...]]:
    """The pipe on which a macOS session lets each command it forked begin.

    Bash calls `setpgid` for a job in the parent and in the child. macOS can
    refuse the child's call while the parent's is under way, and the parent's
    call is then lost if the child has replaced itself by the time it lands: the
    command stays in the session's own group, where nothing that ends a command
    by its group reaches it. A command that begins only after the parent's call
    has returned cannot lose it. Linux makes the two calls one after the other
    under one lock, so its sessions have no gate.

    One descriptor is both ends of the pipe. Its name is gone before bash runs.
    """

    if sys.platform != "darwin":
        yield ()
        return
    with tempfile.TemporaryDirectory(prefix="perdura-fork-gate-") as directory:
        path = Path(directory) / "gate"
        os.mkfifo(path, 0o600)
        descriptor = os.open(path, os.O_RDWR | os.O_CLOEXEC)
    try:
        yield (descriptor,)
    finally:
        os.close(descriptor)


@dataclass
class ShellInvocation:
    """Kernel-internal handle to a background shell command."""

    invocation_id: str
    _future: asyncio.Future[ShellResult]
    _read_output: Callable[[], ShellOutput]
    _read_running_as: Callable[[], ShellRunningAs | None]
    _read_execution: Callable[[], ShellExecutionInterval | None]

    async def result(self) -> ShellResult:
        return await self._future

    @property
    def completion(self) -> asyncio.Future[ShellResult]:
        return self._future

    @property
    def running_as(self) -> ShellRunningAs | None:
        return self._read_running_as()

    def output(self) -> ShellOutput:
        return self._read_output()

    def execution_interval(self) -> ShellExecutionInterval | None:
        return self._read_execution()


class _InvocationTimeoutExpired(_subprocess.TimeoutExpired):
    """An invocation's deadline elapsed.

    ``still_running`` is True when bash still holds the command, which is the
    session-builtin case: the deadline settles the Handle and does not signal.
    """

    still_running: bool

    def __init__(
        self,
        cmd: str,
        timeout: float,
        output: str | bytes | None = None,
        stderr: str | bytes | None = None,
        *,
        still_running: bool,
    ) -> None:
        super().__init__(cmd, timeout, output=output, stderr=stderr)
        self.still_running = still_running


@dataclass
class _PendingShellInvocation:
    invocation_id: str
    future: asyncio.Future[ShellResult]
    sentinel: str
    payload: bytes
    timeout: int | None
    capture: ShellOutputCapture = field(default_factory=ShellOutputCapture)
    running_as: ShellRunningAs = ShellRunningAs.NOT_STARTED
    # The streams this invocation's start line has been read on and its end
    # line has not: a line read on one of them is this invocation's output.
    open_streams: set[ShellStream] = field(default_factory=set)
    ended_streams: set[ShellStream] = field(default_factory=set)
    exit_line: str = ""
    job_pid: int | None = None
    stop_error: Exception | None = None
    started: asyncio.Event = field(default_factory=asyncio.Event)
    stopping: asyncio.Event = field(default_factory=asyncio.Event)
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    end_task: asyncio.Task[None] | None = None
    cancel_requested: bool = False
    deadline_task: asyncio.Task[None] | None = None
    observed_start: tuple[OccurredAt, float] | None = None
    observed_end: float | None = None

    def record_end(self) -> None:
        if self.observed_start is not None and self.observed_end is None:
            self.observed_end = time.monotonic()

    def execution_interval(self) -> ShellExecutionInterval | None:
        if self.observed_start is None or self.observed_end is None:
            return None
        started_at, monotonic_start = self.observed_start
        return ShellExecutionInterval(
            started_at=started_at, seconds=self.observed_end - monotonic_start
        )


class PersistentShell:
    """Long-lived bash subprocess for ShellSessionHandle."""

    def __init__(
        self,
        *,
        host_environment: HostExecutionSnapshot,
        host_execution: HostExecutionPolicy,
        task_dotenv: CapturedTaskDotenv,
        bwrap_cmd: list[str] | None = None,
        registry: ProcessRegistry | None = None,
        namespaces: TaskSessionNamespaces = NO_TASK_SESSION_NAMESPACES,
        isolation_released: bool = False,
    ) -> None:
        self._host_environment = host_environment
        self._host_execution = host_execution
        self._task_dotenv = task_dotenv
        self._namespaces = namespaces
        self._managed: ManagedProcess | None = None
        self._pump_tasks: tuple[asyncio.Task[None], ...] = ()
        self._write_lock = asyncio.Lock()
        self._start_lock = asyncio.Lock()
        # Submitted and not yet handed to bash, in submission order. bash is
        # given one invocation at a time, so its stdin is free for the one
        # request this session ever sends a running command: end now.
        self._queue: deque[_PendingShellInvocation] = deque()
        # The invocation bash was handed and has not reported ended.
        self._current: _PendingShellInvocation | None = None
        self._output_limit: int | None = None
        self._splitters: dict[ShellStream, LineSplitter] = {}
        self._running = False
        self._stopping = False
        self._close_task: asyncio.Task[None] | None = None
        self._failure: Exception | None = None
        self._cwd = "."
        self._bwrap_cmd = bwrap_cmd
        self._registry = registry
        self._isolation_released = isolation_released

    def start(self, cwd: str) -> None:
        self._cwd = cwd

    async def start_ready(self, cwd: str) -> None:
        """Acknowledge the owned process before launch authority is released."""
        self.start(cwd)
        await self._ensure_started()

    def get_env(self) -> dict[str, str]:
        return build_task_process_environment(
            host_environment=self._host_environment,
            host_execution=self._host_execution,
            task_dotenv=self._task_dotenv,
            workdir=self._cwd,
            runtime={**_SHELL_RUNTIME_ENV, **self._namespaces.runtime_environment},
            isolation_released=self._isolation_released,
            guarantee_executables=True,
        )

    @property
    def namespaces(self) -> TaskSessionNamespaces:
        """What this session's processes enter, and what closes with it."""

        return self._namespaces

    @property
    def network_injections(self) -> tuple[NetworkDestinationRequirement, ...]:
        """The Task-facing endpoints admitted for this live session."""

        return self._namespaces.network_injections

    def begin_network_invocation(self, operation_id: str) -> None:
        """Bind this session's gateway to the invocation about to run.

        Registration happens before the command can open a socket, so a refusal
        the gateway makes belongs to a live operation rather than to nothing.
        """

        self._namespaces.begin_network_invocation(operation_id)

    def refresh_network_egress(self, authority: NetworkEgressPort) -> None:
        if not isinstance(authority, TaskEgressAuthority):
            raise TypeError(
                "shell.py:PersistentShell.refresh_network_egress: expected "
                f"TaskEgressAuthority; actual={type(authority).__qualname__}"
            )
        # The traffic of a command that outlives the call which started it is
        # its own: it keeps the Context's current network permission for as long
        # as any invocation of this session still runs, whichever call or
        # command came last.
        route = authority.live_or_resource_background(
            self._namespaces.has_open_network_invocation
        )
        if not isinstance(route, TaskEgressAuthority):
            raise TypeError(
                "shell.py:PersistentShell.refresh_network_egress: expected "
                f"TaskEgressAuthority; actual={type(route).__qualname__}"
            )
        self._namespaces.refresh_network_egress(route)

    def close_network_invocation(
        self, operation_id: str
    ) -> tuple[PermissionRefusal, ...]:
        return self._namespaces.close_network_invocation(operation_id)

    async def _do_start(self) -> None:
        await run_sync(self._namespaces.require_current)
        cwd = self._cwd
        env = self.get_env()
        process_registry = self._registry
        if process_registry is None:
            raise RuntimeError("persistent shell requires a process registry")
        argv = (
            self._bwrap_cmd
            if self._bwrap_cmd is not None
            else ["bash", "--norc", "--noprofile"]
        )
        filesystem = self._namespaces.filesystem_lease
        cwd_descriptor = None if filesystem is None else filesystem.cwd_descriptor
        # Every start, including a restart, gives bwrap its own unread copy of
        # the seccomp program.
        with (
            _fork_gate() as gate_descriptors,
            native_seccomp_launch(
                self._namespaces.wrap(
                    (
                        *argv,
                        *(("-s", "--") if gate_descriptors else ()),
                        *(descriptor_token(gate) for gate in gate_descriptors),
                    )
                )
            ) as (launch_argv, seccomp_descriptors),
        ):
            managed = await ManagedProcess.spawn(
                launch_argv,
                kind=ManagedProcessKind.SHELL,
                cwd=cwd if cwd_descriptor is None else None,
                cwd_descriptor=cwd_descriptor,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                new_session=True,
                registry=process_registry,
                pass_fds=(
                    *self._namespaces.pass_fds,
                    *seccomp_descriptors,
                    *gate_descriptors,
                ),
            )
        stdin = managed.stdin
        stdout = managed.stdout
        stderr = managed.stderr
        if stdin is None or stdout is None or stderr is None:
            await managed.hard_kill(wait_timeout=5.0)
            raise RuntimeError("subprocess stdio unavailable after start")
        self._managed = managed
        self._running = True
        init = f"{_FORK_GATE_INIT}{_SHELL_INIT}" if gate_descriptors else _SHELL_INIT
        stdin.write(init.encode())
        await stdin.drain()
        self._splitters = {
            ShellStream.STDOUT: LineSplitter(),
            ShellStream.STDERR: LineSplitter(),
        }
        self._pump_tasks = (
            asyncio.create_task(
                self._pump(ShellStream.STDOUT, stdout),
                name="sandbox-shell-stdout-pump",
            ),
            asyncio.create_task(
                self._pump(ShellStream.STDERR, stderr),
                name="sandbox-shell-stderr-pump",
            ),
        )
        logger.debug(f"[sandbox.shell] started pid={managed.pid} cwd={cwd!r}")

    async def _ensure_started(self) -> None:
        self._require_open()
        if self._running and self._managed is not None:
            return
        async with self._start_lock:
            self._require_open()
            if self._running and self._managed is not None:
                return
            await self._do_start()
            self._require_open()

    def _require_open(self) -> None:
        if self._failure is not None:
            raise RuntimeError(
                "persistent shell session is terminally failed; create a new "
                f"shell session: {type(self._failure).__name__}: {self._failure}"
            ) from self._failure
        if self._stopping:
            raise RuntimeError("shell session closed")

    @property
    def failure_summary(self) -> str | None:
        failure = self._failure
        if failure is None:
            return None
        return f"{type(failure).__name__}: {failure}"

    async def stop(self) -> None:
        if self._close_task is None:
            self._stopping = True
            self._close_task = asyncio.create_task(
                self._close(), name="sandbox-shell-close"
            )
        await asyncio.shield(self._close_task)

    async def _close(self) -> None:
        try:
            await self._close_session()
        finally:
            filesystem = self._namespaces.filesystem_lease
            if filesystem is not None:
                filesystem.close()

    async def _close_session(self) -> None:
        async with asyncio.timeout(_CLOSE_BUDGET_SECONDS):
            async with self._start_lock:
                self._running = False
                interrupted = self._current
                self._fail_pending_invocations(
                    self._failure or RuntimeError("shell session closed")
                )
                for pump_task in self._pump_tasks:
                    pump_task.cancel()
                await asyncio.gather(*self._pump_tasks, return_exceptions=True)
                managed = self._managed
                if managed is not None:
                    async with self._write_lock:
                        stdin = managed.stdin
                        if stdin is not None:
                            try:
                                stdin.close()
                            except Exception as exc:
                                logger.debug(
                                    f"[sandbox.shell] stdin close failed: {exc}"
                                )
                    await _terminate_tree(managed.identity, include_root=False)
                    await managed.terminate(grace_s=_REAP_SECONDS)
                    if managed.is_alive:
                        raise RuntimeError(
                            "shell close could not confirm process exit; "
                            f"pid={managed.pid}"
                        )
                if interrupted is not None:
                    interrupted.record_end()
                await self._namespaces.aclose()
                self._pump_tasks = ()
                self._managed = None

    def get_cwd(self) -> str:
        managed = self._managed
        if not self._running or managed is None:
            return self._cwd
        return process_cwd(managed.pid, self._cwd)

    async def spawn(
        self, command: tuple[str, ...], timeout: int | None
    ) -> ShellInvocation:
        return await self.spawn_with_env(command, timeout)

    async def execute(
        self, command: tuple[str, ...], timeout: int | None
    ) -> ShellResult:
        return await (await self.spawn(command, timeout)).result()

    def bound_output(self, byte_limit: int) -> None:
        if self._current is not None or self._queue or byte_limit < 128:
            raise ValueError("Shell output must be bounded before dispatch")
        self._output_limit = byte_limit

    async def spawn_with_env(
        self,
        command: tuple[str, ...],
        timeout: int | None,
        *,
        env: dict[str, str] | None = None,
        stdin_text: str | None = None,
        before_release: ShellReleaseFence | None = None,
    ) -> ShellInvocation:
        # One check covers both the caller's invocation environment and the
        # resolved secrets that were merged into it before this call.
        if env:
            require_caller_environment_names(
                env,
                source="shell invocation environment",
            )
        await self._ensure_started()
        sentinel = uuid.uuid4().hex
        future: asyncio.Future[ShellResult] = asyncio.get_running_loop().create_future()
        pending = _PendingShellInvocation(
            invocation_id=uuid.uuid4().hex,
            future=future,
            sentinel=sentinel,
            payload=self._build_payload(
                command, sentinel, env=env, stdin_text=stdin_text
            ),
            timeout=timeout,
            capture=ShellOutputCapture(self._output_limit),
        )
        # Neither the dispatcher nor a running predecessor can see this
        # invocation until its durable owner has admitted the release.
        if before_release is not None:
            await before_release()
        self._queue.append(pending)
        # A caller that is stopped here must still learn which invocation it
        # started, or nothing could end it.
        with CancelScope(shield=True):
            await self._dispatch()
        return ShellInvocation(
            invocation_id=pending.invocation_id,
            _future=future,
            _read_output=lambda: self._output_of(pending),
            _read_running_as=lambda: (
                None if pending.ended.is_set() else pending.running_as
            ),
            _read_execution=pending.execution_interval,
        )

    async def cancel_invocation(self, invocation_id: str) -> ShellCancelOutcome:
        for queued in self._queue:
            if queued.invocation_id == invocation_id:
                self._queue.remove(queued)
                self._settle_without_running(queued)
                queued.future.cancel()
                return ShellCancelOutcome.CANCELLED
        pending = self._current
        if pending is None or pending.invocation_id != invocation_id:
            return ShellCancelOutcome.ALREADY_ENDED
        await self._await_control(pending.started, pending, waiting_for="start")
        if pending.running_as is ShellRunningAs.SESSION_SHELL:
            return ShellCancelOutcome.RUNS_IN_SESSION_SHELL
        pending.cancel_requested = True
        await self._request_end(pending)
        await self._await_control(pending.ended, pending, waiting_for="end")
        if pending.future.cancelled():
            return ShellCancelOutcome.CANCELLED
        return ShellCancelOutcome.ALREADY_ENDED

    @staticmethod
    async def _await_control(
        event: asyncio.Event,
        pending: _PendingShellInvocation,
        *,
        waiting_for: str,
    ) -> None:
        try:
            await asyncio.wait_for(event.wait(), _CONTROL_WAIT_SECONDS)
        except TimeoutError:
            raise ShellCommandOutlivedItsEnd(
                "shell.py:PersistentShell.cancel_invocation: the session did "
                f"not report the invocation's {waiting_for} within "
                f"{_CONTROL_WAIT_SECONDS:g}s; invocation_id="
                f"{pending.invocation_id!r} running_as={pending.running_as.value!r}"
            ) from None

    async def _dispatch(self) -> None:
        """Hand bash the next queued invocation once it has none."""

        async with self._write_lock:
            while self._current is None and self._queue:
                pending = self._queue.popleft()
                if pending.future.done():
                    # Its owner stopped waiting for it before it began.
                    self._settle_without_running(pending)
                    continue
                self._current = pending
                try:
                    await self._write(pending.payload)
                except Exception as error:
                    await self._fail_after_failure(
                        RuntimeError(
                            "bash process did not accept a command: "
                            f"{type(error).__name__}: {error}"
                        )
                    )
                    return

    async def _write(self, data: bytes) -> None:
        # The lifecycle lock keeps the held descriptors alive for the worker.
        # Drain outside it so shutdown can close stdin if the child stops reading.
        async with self._start_lock:
            self._require_open()
            await run_sync(self._namespaces.require_current)
            self._require_open()
            managed = self._managed
            stdin = managed.stdin if managed is not None else None
            if stdin is None:
                raise RuntimeError("persistent shell stdin is unavailable")
            stdin.write(data)
        await stdin.drain()

    async def _request_end(self, pending: _PendingShellInvocation) -> None:
        """Ask bash to kill the process group of the invocation it is running.

        The reader consumes one empty line and interrupts bash's wait. On
        macOS the trap holds bash until the Host has stopped the job and its
        descendants. The write lock keeps any late line ahead of the next job.
        """

        if (
            self._current is not pending
            or pending.running_as is not ShellRunningAs.PROCESS_GROUP
        ):
            return
        if pending.end_task is None:
            pending.end_task = asyncio.create_task(
                self._send_end_request(pending), name="sandbox-shell-invocation-stop"
            )
        await asyncio.shield(pending.end_task)

    async def _send_end_request(self, pending: _PendingShellInvocation) -> None:
        async with self._write_lock:
            if self._current is not pending:
                return
            try:
                await self._write(b"\n")
                if sys.platform == "darwin":
                    try:
                        await self._await_control(
                            pending.stopping,
                            pending,
                            waiting_for="stop acknowledgement",
                        )
                        managed = self._managed
                        if managed is not None and pending.job_pid is not None:
                            await _terminate_tree(
                                managed.identity, invocation_pid=pending.job_pid
                            )
                    except Exception as error:
                        pending.stop_error = error
                    finally:
                        await self._write(b"\n")
            except Exception as error:
                logger.debug(f"[sandbox.shell] end request not written: {error}")

    async def _end_at_deadline(self, pending: _PendingShellInvocation) -> None:
        timeout = pending.timeout
        if timeout is None:
            return
        await asyncio.sleep(timeout)
        if pending.running_as is ShellRunningAs.SESSION_SHELL:
            if self._current is not pending or pending.future.done():
                return
            output = self._output_of(pending)
            pending.future.set_exception(
                _InvocationTimeoutExpired(
                    "shell",
                    timeout,
                    output=output.stdout,
                    stderr=output.stderr,
                    still_running=True,
                )
            )
            pending.future.exception()
            return
        await self._request_end(pending)

    @staticmethod
    def _build_payload(
        command: tuple[str, ...],
        sentinel: str,
        *,
        env: dict[str, str] | None,
        stdin_text: str | None = None,
    ) -> bytes:
        argv_line = " ".join(shlex.quote(part) for part in command)
        env_prefixed = argv_line
        if env:
            assignments = [
                f"{name}={shlex.quote(value)}" for name, value in sorted(env.items())
            ]
            env_prefixed = f"env {' '.join(assignments)} {argv_line}"
        # Feed the resolved stdin secret through a pipe so the plaintext stays in
        # the host bash session and never lands on the target command's argv.
        # With no stdin_text, the command gets an explicit empty stdin: this
        # bash reads its invocations from its own stdin, and a command that
        # read that stream would take the end request meant for its reader.
        # That pipe is not the caller's, so a session's `pipefail` does not judge
        # it: a command may well end before it has read all of its stdin.
        feed_stdin = (
            None
            if stdin_text is None
            else "{ set +o pipefail; } 2>/dev/null; "
            f"printf '%s\\n' {shlex.quote(stdin_text)}"
        )
        command_line = (
            f"{env_prefixed} < /dev/null"
            if feed_stdin is None
            else f"{feed_stdin} | {env_prefixed}"
        )
        # An external command runs as its own background job and so as its own
        # process group, which is what lets its deadline or a cancel kill that
        # group and leave this bash, its queue and its state alone. A shell
        # builtin or function (`cd`, `export`, `source`) must run in this bash
        # to change its state, so it stays in the foreground and has no group
        # to kill.
        if env or stdin_text is not None:
            isolated = "true"
        else:
            isolated = f'[ "$(type -t -- {shlex.quote(command[0])})" = file ]'
        end_lines = (
            f"printf '\\n{sentinel}{_ENDED} %s\\n' \"$__exit_code__\" >&98; "
            f"printf '\\n{sentinel}{_ENDED}\\n' >&99\n"
        )
        stop_job = (
            f'printf "\\n{sentinel}{_STOPPING}%s\\n" "$__perdura_j" >&98; '
            "IFS= read -r __perdura_ack || :"
            if sys.platform == "darwin"
            else (
                "kill -TERM -- -$__perdura_j || :; "
                f"if kill -0 -- -$__perdura_j; then command sleep {_TERM_GRACE_SECONDS}; fi"
            )
        )
        # On macOS the forked child waits at the fork gate for this invocation's
        # own token, which this bash writes once its fork has returned. A lone
        # command waits while its stdin is being named, so it is still all its
        # subshell holds and bash still replaces that subshell with it: it stays
        # the leader of its group, and a session's `set -x` shows only it.
        if sys.platform == "darwin":
            go = f"{sentinel} go"
            wait_to_begin = (
                f"{{ until [ \"${{__perdura_go-}}\" = '{go}' ]; do "
                "IFS= read -r __perdura_go || break; done; } <&96 >/dev/null 2>&1"
            )
            gated_command = (
                f'{env_prefixed} < /dev/null"$({wait_to_begin})" 96<&-'
                if feed_stdin is None
                else f"{wait_to_begin}; {feed_stdin} 96<&- | {env_prefixed} 96<&-"
            )
            open_gate = f"printf '%s\\n' '{go}' >&96\n"
        else:
            gated_command, open_gate = command_line, ""
        # The session's options are the caller's, `set -e` among them, so no step
        # of this wrapper may fail unchecked. A failing builtin is only reported,
        # as an external command is. What runs the caller's own code in this bash
        # (a function, `source`, `eval`) is left unchecked, because bash ignores
        # `set -e` throughout a command whose status is checked; such code then
        # ends this bash where it fails, as it ends any script.
        run_in_session = f"{command_line} 2>&97\n__exit_code__=$?\n"
        if _RUNS_SESSION_CODE.isdisjoint(command[:3]):
            run_in_session = (
                f'case "$-:$(type -t -- {shlex.quote(command[0])})" in\n'
                f"*:function)\n{run_in_session};;\n"
                "*e*:*)\n"
                f"__exit_code__=0; {command_line} 2>&97 || __exit_code__=$?\n;;\n"
                f"*)\n{run_in_session};;\n"
                "esac\n"
            )
        # The whole invocation is one group command, so bash has read all of
        # it before it runs any of it and its stdin holds nothing of it while
        # the command runs. The reader then waits on that stdin for one line,
        # the Host's request to end this command, and signals this bash, whose
        # handler kills the command's group. The reader is killed and reaped
        # before the end line is written, so nothing it does can reach the
        # invocation after this one.
        #
        # Apply the wrapper's stderr redirection to the whole compound command,
        # before a session DEBUG trap can run for its first simple command.
        # Restore the invocation stream only on the actual user command; the
        # compound redirection restores the session descriptors when it ends.
        # Between the command's start and end line only its own group holds
        # this session's stderr: the command is handed descriptor 2 as 97, and
        # this bash keeps /dev/null there until the end line is written. What
        # this bash says for itself while it forks, waits and kills, and what
        # a forked child says before its redirections apply (a `setpgid` that
        # lost the race with its parent's), is therefore no command's output.
        # `set -m` gives a background job its own process group, which is how
        # the command's whole tree is killed without touching this bash, and
        # lets the reader take this bash's stdin; it is on for those two forks
        # only, so a script this bash runs itself forks no jobs.
        return (
            "{\n"
            f"if {isolated}; then\n"
            f"printf '\\n{sentinel}{_STARTED_AS_PROCESS_GROUP}\\n' >&98; "
            f"printf '\\n{sentinel}{_STARTED}\\n' >&99\n"
            "set -m\n"
            f"( {gated_command} ) 2>&97 97>&- 98>&- 99>&- &\n"
            "__perdura_j=$!\n"
            f"{open_gate}"
            "__perdura_e=\n"
            f"trap '__perdura_e=1; {stop_job}; kill -KILL -- -$__perdura_j || :' USR1\n"
            "( IFS= read -r __perdura_l <&9 && kill -USR1 $$ ) "
            "9<&0 96>&- 97>&- 98>&- 99>&- >/dev/null 2>&1 &\n"
            "__perdura_h=$!\n"
            "set +m\n"
            # SIGTERM or SIGHUP on this bash (a Host shutdown) must not orphan
            # the groups it started in process groups of their own.
            "trap 'kill -KILL -- -$__perdura_j -$__perdura_h || :; "
            "builtin exit 143' TERM HUP\n"
            "__exit_code__=0; wait $__perdura_j || __exit_code__=$?\n"
            'if [ -n "$__perdura_e" ]; then wait $__perdura_j || :; fi\n'
            "trap - TERM HUP\n"
            "kill -KILL -- -$__perdura_h || :; wait $__perdura_h || :\n"
            "trap ':' USR1\n"
            f'if [ -n "$__perdura_e" ]; then __exit_code__={_ENDED_ON_REQUEST}; fi\n'
            f"{end_lines}"
            "else\n"
            f"printf '\\n{sentinel}{_STARTED_IN_SESSION_SHELL}\\n' >&98; "
            f"printf '\\n{sentinel}{_STARTED}\\n' >&99\n"
            f"{run_in_session}"
            f"{end_lines}"
            "fi\n"
            "} 97>&2 2>/dev/null\n"
        ).encode()

    async def _pump(self, stream: ShellStream, reader: asyncio.StreamReader) -> None:
        # Manual byte-chunked read and line split, deliberately not
        # asyncio.StreamReader.readline()/readuntil(): those enforce a fixed
        # internal search limit and raise on any single line over it, which
        # was once mistaken for the bash process itself having died.
        splitter = self._splitters[stream]
        try:
            while chunk := await reader.read(_READ_CHUNK_BYTES):
                arrived = time.time()
                limit = self._output_limit
                for raw_line in splitter.feed(
                    chunk, line_limit=None if limit is None else limit + 1
                ):
                    if self._consume_line(stream, raw_line, arrived):
                        await self._dispatch()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(f"[sandbox.shell] {stream.value} pump failed: {exc}")
        finally:
            if stream is ShellStream.STDOUT and not self._stopping:
                managed = self._managed
                returncode = managed.returncode if managed is not None else None
                self._running = False
                if managed is not None and managed.stop_requested:
                    # The process's owner (Host shutdown) stopped it: its
                    # output ending is that stop arriving, not a death. The
                    # session is still over, so it fails terminally and its
                    # pending invocations learn why.
                    logger.info(
                        "[sandbox.shell] bash process stopped by its owner; "
                        f"returncode={returncode!r}"
                    )
                    await self._fail_after_failure(
                        RuntimeError(
                            "bash process was stopped by its owner; "
                            f"returncode={returncode!r}"
                        )
                    )
                elif (ended := await self._ended_by_its_own_command()) is not None:
                    logger.info(f"[sandbox.shell] {ended}")
                    await self._fail_after_failure(ended)
                else:
                    logger.error(
                        "[sandbox.shell] bash process died unexpectedly; "
                        f"returncode={returncode!r}"
                    )
                    await self._fail_after_failure(
                        RuntimeError(
                            f"bash process died unexpectedly; returncode={returncode!r}"
                        )
                    )

    async def _ended_by_its_own_command(self) -> ShellSessionEndedItself | None:
        """Why bash is gone, when it exited while it ran a command itself."""

        pending, managed = self._current, self._managed
        if (
            managed is None
            or pending is None
            or pending.running_as is not ShellRunningAs.SESSION_SHELL
        ):
            return None
        try:
            status = await managed.wait(_REAP_SECONDS)
        except TimeoutError:
            return None
        if status is None or status < 0:
            return None
        return ShellSessionEndedItself(status)

    def _consume_line(
        self, stream: ShellStream, raw_line: bytes, arrived: float
    ) -> bool:
        """Take one line of one stream; True when it ended the invocation."""

        pending = self._current
        if pending is None:
            return False
        line = raw_line.decode(errors="replace")
        if not line.startswith(pending.sentinel):
            if stream in pending.open_streams:
                pending.capture.add(stream, line, arrived)
            return False
        framing = line[len(pending.sentinel) :]
        if framing.startswith(_STOPPING) and stream is ShellStream.STDOUT:
            pid = framing[len(_STOPPING) :]
            if pid.isascii() and pid.isdecimal() and len(pid) <= 10:
                pending.job_pid = int(pid)
                pending.stopping.set()
            return False
        if framing.startswith(_STARTED):
            pending.open_streams.add(stream)
            if stream is ShellStream.STDOUT:
                self._mark_started(pending, framing)
            return False
        if not framing.startswith(_ENDED):
            return False
        pending.open_streams.discard(stream)
        pending.ended_streams.add(stream)
        if stream is ShellStream.STDOUT:
            pending.exit_line = framing[len(_ENDED) :].strip()
        if pending.ended_streams != {ShellStream.STDOUT, ShellStream.STDERR}:
            return False
        self._complete_pending_invocation(pending)
        return True

    def _mark_started(self, pending: _PendingShellInvocation, framing: str) -> None:
        if framing == _STARTED_AS_PROCESS_GROUP:
            pending.running_as = ShellRunningAs.PROCESS_GROUP
        else:
            pending.running_as = ShellRunningAs.SESSION_SHELL
        # The deadline starts here, when bash reaches the command, not
        # when it was submitted.
        pending.observed_start = OccurredAt(time.time()), time.monotonic()
        if pending.timeout is not None:
            pending.deadline_task = asyncio.create_task(
                self._end_at_deadline(pending),
                name="sandbox-shell-invocation-deadline",
            )
        pending.started.set()

    def _output_of(self, pending: _PendingShellInvocation) -> ShellOutput:
        """What `pending` has written so far, the line still open included."""

        if (
            pending.future.done()
            and not pending.future.cancelled()
            and pending.future.exception() is None
        ):
            return pending.future.result().output
        texts: dict[ShellStream, str] = {}
        for stream in ShellStream:
            lines = pending.capture.lines(stream)
            open_line = b""
            if pending is self._current and stream in pending.open_streams:
                splitter = self._splitters.get(stream)
                open_line = b"" if splitter is None else splitter.open_line
            texts[stream] = "\n".join(
                (*lines, open_line.decode(errors="replace")) if open_line else lines
            )
        return ShellOutput(
            stdout=texts[ShellStream.STDOUT],
            stderr=texts[ShellStream.STDERR],
            order=pending.capture.order,
        )

    def _complete_pending_invocation(self, pending: _PendingShellInvocation) -> None:
        """Settle the invocation bash just reported ended and free bash for the next."""

        pending.record_end()
        if self._current is pending:
            self._current = None
        self._settle_without_running(pending)
        pending.capture.trim_trailing_blank_lines()
        if pending.future.done():
            return
        if pending.stop_error is not None:
            pending.future.set_exception(pending.stop_error)
            pending.future.exception()
            return
        stdout = "\n".join(pending.capture.lines(ShellStream.STDOUT))
        stderr = "\n".join(pending.capture.lines(ShellStream.STDERR))
        if pending.exit_line == _ENDED_ON_REQUEST and pending.cancel_requested:
            pending.future.cancel()
            return
        if pending.exit_line == _ENDED_ON_REQUEST and pending.end_task is not None:
            pending.future.set_exception(
                _subprocess.TimeoutExpired(
                    "shell", pending.timeout or 0, output=stdout, stderr=stderr
                )
            )
            pending.future.exception()
            return
        if pending.exit_line == _ENDED_ON_REQUEST:
            # Something inside the session signalled this bash itself: the
            # group was killed, and that is what its exit status says.
            exit_code = 128 + signal.SIGKILL
        else:
            try:
                exit_code = int(pending.exit_line)
            except ValueError:
                exit_code = 0
        pending.future.set_result(
            ShellResult(
                stdout=stdout,
                stderr=stderr,
                exit_code=exit_code,
                order=pending.capture.order,
                stdout_overflowed=pending.capture.stdout_overflowed,
            )
        )
        # The result now holds every line; the capture would hold them twice.
        pending.capture = ShellOutputCapture()

    @staticmethod
    def _settle_without_running(pending: _PendingShellInvocation) -> None:
        """Release everything that waits on `pending` besides its result."""

        deadline_task = pending.deadline_task
        pending.deadline_task = None
        if deadline_task is not None:
            deadline_task.cancel()
        pending.open_streams.clear()
        pending.started.set()
        pending.ended.set()
        pending.stopping.set()

    @property
    def failed(self) -> bool:
        return self._failure is not None

    async def _fail_after_failure(self, error: Exception) -> None:
        """Terminally fail the session after its persistent bash is lost.

        A replacement bash process cannot restore arbitrary cwd, exports,
        shell functions, running children, or process-local state. Reusing the
        same session identity after a failure would therefore make a new shell
        look like the old one. The caller must create a new explicit session.
        """
        if self._failure is None:
            self._failure = error
        await self.stop()

    def _fail_pending_invocations(self, error: Exception) -> None:
        current = self._current
        self._current = None
        pending_invocations = (
            *(() if current is None else (current,)),
            *self._queue,
        )
        self._queue.clear()
        for pending in pending_invocations:
            self._settle_without_running(pending)
            if not pending.future.done():
                pending.future.set_exception(error)
                pending.future.exception()


async def _terminate_tree(
    root_identity: ProcessIdentity | None,
    *,
    invocation_pid: int | None = None,
    include_root: bool = True,
) -> None:
    """Stop owned descendants even if they started a separate group or session."""
    if root_identity is None or not process_identity_still_alive(root_identity):
        return
    try:
        root = psutil.Process(root_identity.pid)
        if invocation_pid is not None:
            # A frame from bash is evidence, not authority to signal a Host PID.
            job = next(
                (child for child in root.children() if child.pid == invocation_pid),
                None,
            )
            if job is None:
                return
            root = job
        processes = root.children(recursive=True)
    except psutil.NoSuchProcess:
        return
    if include_root:
        processes.append(root)
    owned = []
    for process in processes:
        identity = capture_process_identity(process.pid)
        if identity is None:
            continue
        try:
            process.terminate()
        except psutil.NoSuchProcess:
            continue
        owned.append((process, identity))
    if not owned:
        return
    exits = asyncio.gather(
        *(wait_for_process_identity_exit(identity) for _, identity in owned)
    )
    try:
        try:
            await asyncio.wait_for(asyncio.shield(exits), _TERM_GRACE_SECONDS)
            return
        except TimeoutError:
            for process, identity in owned:
                if not process_identity_still_alive(identity):
                    continue
                try:
                    process.kill()
                except psutil.NoSuchProcess:
                    continue
        await asyncio.wait_for(asyncio.shield(exits), _REAP_SECONDS)
    finally:
        if not exits.done():
            exits.cancel()
            await asyncio.gather(exits, return_exceptions=True)
