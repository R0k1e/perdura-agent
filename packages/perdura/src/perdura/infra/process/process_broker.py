from __future__ import annotations

import array
import asyncio
import base64
import os
import signal
import socket
import stat
import sys
from collections import deque
from collections.abc import AsyncIterator, Buffer, Callable, Coroutine
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from uuid import uuid4

from anyio import CancelScope, CapacityLimiter, to_thread
from loguru import logger
from perdura.infra.process.descriptor_tokens import descriptor_token
from perdura.infra.process.launch_backstop import LAUNCH_BACKSTOP_SECONDS
from perdura.infra.process.process_group import signal_group_or_leader
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
    wait_for_process_identity_exit,
)
from perdura.infra.process.process_session import (
    kill_owned_session,
    owned_session_members,
    release_owned_session,
)
from perdura.infra.process.protocol import (
    BROKER_RESPONSE_ADAPTER,
    PROCESS_OUTPUT_WINDOW_BYTES,
    PROCESS_STREAM_CHUNK_BYTES,
    BrokerProcessId,
    BrokerReady,
    BrokerRequest,
    BrokerRequestId,
    BrokerShutdown,
    ConfirmProcess,
    ManagedProcessKind,
    ProcessAcquired,
    ProcessExited,
    ProcessOutput,
    ProcessOutputChannel,
    ProcessOutputCredit,
    ProcessSpawned,
    ProcessSpawnFailed,
    ProcessStdin,
    ProcessStdinDrained,
    ProcessStreamMode,
    ReapSource,
    SignalProcess,
    SpawnProcess,
)

_REQUEST_QUEUE_CAPACITY = 256
_BROKER_PROTOCOL_LIMIT_BYTES = 4 * 1024 * 1024
_PROCESS_READER_LIMIT_BYTES = 64 * 1024


class ProcessBrokerError(RuntimeError):
    pass


class ProcessBrokerLost(ProcessBrokerError):
    pass


class ProcessSpawnError(ProcessBrokerError):
    pass


class ProcessStartUnanswered(ProcessBrokerError):
    """No answer to a start request arrived within the launch backstop.

    ``may_have_run`` is false only while the command was never released to
    run: it then never runs. Otherwise nobody knows whether it did. The broker
    ends and collects the process whenever its answer arrives.
    """

    def __init__(self, command: str, *, may_have_run: bool) -> None:
        outcome = (
            "it may have run"
            if may_have_run
            else "the command did not run and will not run"
        )
        super().__init__(
            f"the start of {command!r} got no answer within "
            f"{LAUNCH_BACKSTOP_SECONDS:g} seconds; {outcome}"
        )
        self.may_have_run = may_have_run


class BrokerStartFailure(StrEnum):
    """Why the broker's child interpreter never reported readiness."""

    EXITED = "exited"
    UNANSWERED = "unanswered"
    UNEXPECTED_RESPONSE = "unexpected_response"


class ProcessBrokerStartFailed(ProcessBrokerError):
    """The broker child did not report readiness; one error names it and why.

    The start awaits the child's readiness line. ``pid`` is that child,
    ``returncode`` its exit status once it has exited, and ``failure`` whether
    it exited, stayed silent past the launch backstop, or answered with
    something other than readiness.
    """

    def __init__(
        self,
        message: str,
        *,
        pid: int,
        failure: BrokerStartFailure,
        returncode: int | None,
    ) -> None:
        super().__init__(message)
        self.pid = pid
        self.failure = failure
        self.returncode = returncode


@dataclass(frozen=True)
class ExitOutcome:
    """One managed process's exit, bundled with how it was learned.

    Carried as a single value everywhere a process's exit crosses this
    module's boundaries, rather than as two separately-settable fields, so a
    caller can never observe `returncode` and `reap_source` disagreeing or
    arriving one update apart.
    """

    returncode: int | None
    reap_source: ReapSource


@dataclass(frozen=True)
class BrokerSpawnedProcess:
    process_id: BrokerProcessId
    pid: int
    stdin: BrokerProcessInput | None
    stdout: asyncio.StreamReader | None
    stderr: asyncio.StreamReader | None
    exited: asyncio.Future[ExitOutcome]


class BrokerProcessInput:
    def __init__(self, broker: ProcessBroker, process_id: BrokerProcessId) -> None:
        self._broker = broker
        self._process_id = process_id
        self._pending = bytearray()
        self._closed = False
        self._close_task: asyncio.Task[None] | None = None

    def write(self, data: bytes) -> None:
        if self._closed:
            raise RuntimeError(
                "BrokerProcessInput.write: process stdin is closed; "
                f"process_id={self._process_id!r}"
            )
        self._pending.extend(data)

    async def drain(self) -> None:
        if not self._pending:
            await asyncio.sleep(0)
            return
        payload = bytes(self._pending)
        self._pending.clear()
        await self._broker.write_stdin(self._process_id, payload, eof=False)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._close_task = self._broker._start_input_close(
            self._process_id, bytes(self._pending)
        )
        self._pending.clear()

    async def wait_closed(self) -> None:
        if self._close_task is not None:
            await asyncio.shield(self._close_task)


class _BrokerProcessOutput(asyncio.StreamReader):
    _buffer: bytearray

    def __init__(
        self,
        broker: ProcessBroker,
        process_id: BrokerProcessId,
        channel: ProcessOutputChannel,
    ) -> None:
        super().__init__(limit=_PROCESS_READER_LIMIT_BYTES)
        self._broker = broker
        self._process_id = process_id
        self._channel = channel
        self._precredited_bytes = 0

    def _credit(self, size: int) -> None:
        already_credited = min(size, self._precredited_bytes)
        self._precredited_bytes -= already_credited
        size -= already_credited
        for offset in range(0, size, PROCESS_OUTPUT_WINDOW_BYTES):
            self._broker._control_nowait(
                ProcessOutputCredit(
                    process_id=self._process_id,
                    channel=self._channel,
                    size=min(size - offset, PROCESS_OUTPUT_WINDOW_BYTES),
                )
            )

    async def read(self, n: int = -1) -> bytes:
        if n < 0:
            chunks: list[bytes] = []
            while chunk := await self.read(PROCESS_STREAM_CHUNK_BYTES):
                chunks.append(chunk)
            return b"".join(chunks)
        data = await super().read(n)
        self._credit(len(data))
        return data

    async def readuntil(self, separator: Buffer | tuple[Buffer, ...] = b"\n") -> bytes:
        separators: tuple[Buffer, ...] = (
            (separator,) if isinstance(separator, Buffer) else separator
        )
        normalized = tuple(bytes(memoryview(value)) for value in separators)
        if normalized and max(map(len, normalized)) > _PROCESS_READER_LIMIT_BYTES:
            raise ValueError("separator exceeds the bounded process stream limit")
        try:
            data = await super().readuntil(normalized)
        except asyncio.IncompleteReadError as error:
            self._credit(len(error.partial))
            raise
        self._credit(len(data))
        return data

    async def readline(self) -> bytes:
        try:
            return await self.readuntil(b"\n")
        except asyncio.IncompleteReadError as error:
            return error.partial
        except asyncio.LimitOverrunError as error:
            discarded = (
                error.consumed + 1
                if self._buffer.startswith(b"\n", error.consumed)
                else len(self._buffer)
            )
            del self._buffer[:discarded]
            self._credit(discarded)
            raise ValueError(str(error)) from error

    async def readexactly(self, n: int) -> bytes:
        if n < 0:
            raise ValueError("readexactly size must be non-negative")
        chunks: list[bytes] = []
        remaining = n
        try:
            while remaining > 0:
                chunk = await self.read(min(remaining, PROCESS_STREAM_CHUNK_BYTES))
                if not chunk:
                    raise asyncio.IncompleteReadError(b"".join(chunks), n)
                chunks.append(chunk)
                remaining -= len(chunk)
        except asyncio.CancelledError:
            consumed = b"".join(chunks)
            self._buffer[:0] = consumed
            self._precredited_bytes += len(consumed)
            raise
        return b"".join(chunks)


@dataclass
class _ProcessState:
    stdin: BrokerProcessInput | None
    stdout: asyncio.StreamReader | None
    stderr: asyncio.StreamReader | None
    started: asyncio.Future[ProcessSpawned]
    exited: asyncio.Future[ExitOutcome]
    identity: ProcessIdentity | None = None
    input_lock: asyncio.Lock | None = None
    output_pending: int = 0
    released_to_run: bool = False
    abandoned: bool = False


def _release_unpublished_future[T](future: asyncio.Future[T]) -> None:
    """Retire one Future retained only by an unpublished spawn."""
    if not future.done():
        future.cancel()
    elif not future.cancelled():
        future.exception()


@dataclass(frozen=True)
class ProcessRecord:
    """Where a Host names its processes for whoever has to end them after it.

    ``keep`` writes, on a worker thread, every process there is. A process runs
    only after it was written. Each process inherits ``mark``, an open file of
    the Instance: whatever holds it was started for this Instance, also when
    the number of its session was given out again.
    """

    keep: Callable[[tuple[ProcessIdentity, ...]], None]
    mark: Path


class ProcessBroker:
    def __init__(
        self,
        process: asyncio.subprocess.Process,
        descriptor_socket: socket.socket,
        on_lost: Callable[[ProcessBrokerLost], None] | None = None,
        record: ProcessRecord | None = None,
    ) -> None:
        if process.stdin is None or process.stdout is None or process.stderr is None:
            raise RuntimeError(
                "ProcessBroker.__init__: broker requires piped standard streams; "
                f"pid={process.pid!r}"
            )
        self._process = process
        self._stdin = process.stdin
        self._stdout = process.stdout
        self._stderr = process.stderr
        self._descriptor_socket = descriptor_socket
        self._on_lost = on_lost
        self._record = record
        self._running_changed = asyncio.Event()
        self._record_task: asyncio.Task[None] | None = None
        self._requests: asyncio.Queue[BrokerRequest] = asyncio.Queue(
            _REQUEST_QUEUE_CAPACITY
        )
        self._controls: deque[BrokerRequest] = deque()
        self._output_grants: dict[
            tuple[BrokerProcessId, ProcessOutputChannel], int
        ] = {}
        self._request_ready = asyncio.Event()
        self._input_waiters: dict[str, asyncio.Future[None]] = {}
        self._input_tasks: set[asyncio.Task[None]] = set()
        self._spawn_cleanup_tasks: set[asyncio.Task[None]] = set()
        self._spawn_waiters: dict[str, asyncio.Future[ProcessSpawned]] = {}
        self._spawn_descriptors: dict[str, tuple[int, ...]] = {}
        self._processes: dict[str, _ProcessState] = {}
        self._writer_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._failure: ProcessBrokerLost | None = None
        self._closing = False
        self._close_task: asyncio.Task[None] | None = None
        self._loss_cleanup_task: asyncio.Task[None] | None = None
        self._identity = capture_process_identity(process.pid)
        self._release_identities: set[ProcessIdentity] = set()
        self._scan_capacity = CapacityLimiter(1)

    @property
    def pid(self) -> int:
        return self._process.pid

    @classmethod
    @asynccontextmanager
    async def running(
        cls,
        *,
        on_lost: Callable[[ProcessBrokerLost], None] | None = None,
        record: ProcessRecord | None = None,
    ) -> AsyncIterator[ProcessBroker]:
        """Own one broker child; ``on_lost`` hears a loss this owner did not ask for.

        It is called once, on the loop, before any pending or live work is
        failed, so its owner can stop admitting work before a waiter resumes.
        """
        parent_socket, child_socket = socket.socketpair(
            socket.AF_UNIX, socket.SOCK_DGRAM
        )
        inherited_standard_streams: list[int] = []
        inherited_marks: list[int] = []
        broker: ProcessBroker | None = None
        process: asyncio.subprocess.Process | None = None
        try:
            inherited_standard_streams.extend(os.dup(fd) for fd in (0, 1, 2))
            if record is not None:
                with record.mark.open("rb") as mark:
                    inherited_marks.append(os.dup(mark.fileno()))
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "perdura.infra.process.broker_server",
                str(child_socket.fileno()),
                *(str(fd) for fd in inherited_standard_streams),
                *(str(fd) for fd in inherited_marks),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                pass_fds=(
                    child_socket.fileno(),
                    *inherited_standard_streams,
                    *inherited_marks,
                ),
                limit=_BROKER_PROTOCOL_LIMIT_BYTES,
            )
            broker = cls(process, parent_socket, on_lost, record)
        except BaseException:
            parent_socket.close()
            if process is not None:
                with CancelScope(shield=True):
                    with suppress(ProcessLookupError):
                        process.kill()
                    async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
                        await process.wait()
            raise
        finally:
            child_socket.close()
            for descriptor in (*inherited_standard_streams, *inherited_marks):
                os.close(descriptor)
        try:
            await broker._start()
            yield broker
        finally:
            with CancelScope(shield=True):
                await broker.aclose()

    async def _start(self) -> None:
        """Wait for the child's readiness line or its exit, whichever comes.

        A slow child on a loaded machine is still starting, so only the launch
        backstop bounds this wait; the child's exit ends it at once, because
        its standard output closes with it.
        """
        pid = self._process.pid
        stderr = b""
        try:
            async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
                line = await self._stdout.readline()
                if not line:
                    stderr = await self._stderr.read()
                    await self._process.wait()
        except TimeoutError as error:
            self._process.kill()
            returncode = await self._process.wait()
            raise ProcessBrokerStartFailed(
                "ProcessBroker._start: the broker child neither reported readiness "
                "nor exited within the launch backstop and was killed; "
                f"pid={pid!r} awaited='readiness line' "
                f"backstop_seconds={LAUNCH_BACKSTOP_SECONDS!r}",
                pid=pid,
                failure=BrokerStartFailure.UNANSWERED,
                returncode=returncode,
            ) from error
        if not line:
            returncode = self._process.returncode
            raise ProcessBrokerStartFailed(
                "ProcessBroker._start: the broker child exited before readiness; "
                f"pid={pid!r} awaited='readiness line' returncode={returncode!r} "
                f"stderr={stderr.decode('utf-8', errors='replace')[:2048]!r}",
                pid=pid,
                failure=BrokerStartFailure.EXITED,
                returncode=returncode,
            )
        ready = BROKER_RESPONSE_ADAPTER.validate_json(line)
        if not isinstance(ready, BrokerReady):
            raise ProcessBrokerStartFailed(
                "ProcessBroker._start: the broker child's first response was not "
                f"readiness; pid={pid!r} awaited='readiness line' "
                f"actual_type={type(ready).__qualname__!r}",
                pid=pid,
                failure=BrokerStartFailure.UNEXPECTED_RESPONSE,
                returncode=self._process.returncode,
            )
        self._writer_task = asyncio.create_task(
            self._writer_loop(), name="process-broker-writer"
        )
        self._reader_task = asyncio.create_task(
            self._reader_loop(), name="process-broker-reader"
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_loop(), name="process-broker-stderr"
        )
        if self._record is not None:
            self._record_task = asyncio.create_task(
                self._record_loop(self._record), name="process-broker-record"
            )

    async def spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        process_kind: ManagedProcessKind,
        cwd: str | None,
        env: dict[str, str] | None,
        stdin: ProcessStreamMode,
        stdout: ProcessStreamMode,
        stderr: ProcessStreamMode,
        new_session: bool,
        inherited_descriptors: tuple[int, ...],
        cwd_descriptor: int | None = None,
    ) -> BrokerSpawnedProcess:
        return await self._spawn(
            argv,
            process_kind=process_kind,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            new_session=new_session,
            inherited_descriptors=inherited_descriptors,
            cwd_descriptor=cwd_descriptor,
        )

    async def spawn_bootstrap(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        inherited_descriptors: tuple[int, ...],
        view_export: socket.socket,
    ) -> BrokerSpawnedProcess:
        """Give only the immutable bootstrap its private channel to the Host.

        The bootstrap reads the channel's number from its last argument. It is
        never a standard stream: bubblewrap's own processes close every other
        descriptor but keep the standard three, so a channel there would stay
        open after the sandbox closed it.
        """
        if (
            view_export.family != socket.AF_UNIX
            or view_export.type != socket.SOCK_STREAM
        ):
            raise ValueError(
                "Bootstrap view export requires a private Unix stream socket"
            )
        descriptor = view_export.fileno()
        if descriptor < 0 or descriptor in inherited_descriptors:
            raise ValueError("Bootstrap view export must be a distinct live descriptor")
        return await self._spawn(
            (*argv, descriptor_token(descriptor)),
            process_kind=ManagedProcessKind.AGENT_BOOTSTRAP,
            cwd=cwd,
            env=env,
            stdin=ProcessStreamMode.DEVNULL,
            stdout=ProcessStreamMode.DEVNULL,
            stderr=ProcessStreamMode.PIPE,
            new_session=True,
            inherited_descriptors=(*inherited_descriptors, descriptor),
            cwd_descriptor=None,
        )

    async def _spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        process_kind: ManagedProcessKind,
        cwd: str | None,
        env: dict[str, str] | None,
        stdin: ProcessStreamMode,
        stdout: ProcessStreamMode,
        stderr: ProcessStreamMode,
        new_session: bool,
        inherited_descriptors: tuple[int, ...],
        cwd_descriptor: int | None,
    ) -> BrokerSpawnedProcess:
        self._raise_if_failed("ProcessBroker.spawn")
        if not argv:
            raise ValueError("ProcessBroker.spawn: argv must be non-empty")
        if cwd_descriptor is not None:
            if (
                cwd is not None
                or cwd_descriptor < 0
                or process_kind is ManagedProcessKind.AGENT_BOOTSTRAP
            ):
                raise ValueError("A held workload directory cannot also use a path")
            if not stat.S_ISDIR(os.fstat(cwd_descriptor).st_mode):
                raise NotADirectoryError(
                    "The acquired workload source is not a directory"
                )
            inherited_descriptors = tuple(
                dict.fromkeys((*inherited_descriptors, cwd_descriptor))
            )
        request_id = BrokerRequestId(uuid4().hex)
        process_id = BrokerProcessId(uuid4().hex)
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[ProcessSpawned] = loop.create_future()
        exited: asyncio.Future[ExitOutcome] = loop.create_future()
        process_input = (
            BrokerProcessInput(self, process_id)
            if stdin is ProcessStreamMode.PIPE
            else None
        )
        state = _ProcessState(
            stdin=process_input,
            stdout=(
                _BrokerProcessOutput(self, process_id, ProcessOutputChannel.STDOUT)
                if stdout is ProcessStreamMode.PIPE
                else None
            ),
            stderr=(
                _BrokerProcessOutput(self, process_id, ProcessOutputChannel.STDERR)
                if stderr is ProcessStreamMode.PIPE
                else None
            ),
            started=waiter,
            exited=exited,
            input_lock=asyncio.Lock(),
            output_pending=int(stdout is ProcessStreamMode.PIPE)
            + int(stderr is ProcessStreamMode.PIPE),
        )
        self._spawn_waiters[str(request_id)] = waiter
        self._processes[str(process_id)] = state
        descriptor_list: list[int] = []
        try:
            descriptor_list.extend(
                os.dup(descriptor) for descriptor in inherited_descriptors
            )
        except BaseException:
            for descriptor in descriptor_list:
                os.close(descriptor)
            self._spawn_waiters.pop(str(request_id), None)
            self._processes.pop(str(process_id), None)
            raise
        descriptors = tuple(descriptor_list)
        self._spawn_descriptors[str(request_id)] = descriptors
        request = SpawnProcess(
            request_id=request_id,
            process_id=process_id,
            process_kind=process_kind,
            argv=tuple(argv),
            cwd=cwd,
            environment=(None if env is None else tuple(sorted(env.items()))),
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            new_session=new_session,
            inherited_descriptors=inherited_descriptors,
            cwd_descriptor=cwd_descriptor,
        )
        accepted = False
        handed_off = False
        try:
            async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
                await self._requests.put(request)
                accepted = True
                self._request_ready.set()
                response = await asyncio.shield(waiter)
        except TimeoutError as error:
            if accepted:
                handed_off = True
                state.abandoned = True
                self._start_spawn_cleanup(
                    self._end_abandoned_spawn(
                        request_id, process_id, waiter, exited, descriptors
                    )
                )
            else:
                self._forget_unsent_spawn(request_id, process_id, waiter, exited)
            unanswered = ProcessStartUnanswered(
                argv[0], may_have_run=state.released_to_run
            )
            logger.error(
                "[process_broker] {}; broker_pid={} process_id={} pid={}",
                unanswered,
                self._process.pid,
                process_id,
                None if state.identity is None else state.identity.pid,
            )
            raise unanswered from error
        except asyncio.CancelledError:
            if accepted:
                handed_off = True
                cleanup = self._start_spawn_cleanup(
                    self._cancel_spawn(
                        request_id, process_id, waiter, exited, descriptors
                    )
                )
                with CancelScope(shield=True):
                    await asyncio.shield(cleanup)
            else:
                self._forget_unsent_spawn(request_id, process_id, waiter, exited)
            raise
        except BaseException:
            self._spawn_waiters.pop(str(request_id), None)
            # Broker-loss cleanup still owns any acquired process identity.
            if self._failure is None:
                self._processes.pop(str(process_id), None)
            _release_unpublished_future(waiter)
            _release_unpublished_future(exited)
            raise
        finally:
            if not handed_off:
                self._spawn_descriptors.pop(str(request_id), None)
                for descriptor in descriptors:
                    os.close(descriptor)
        return BrokerSpawnedProcess(
            process_id=process_id,
            pid=response.pid,
            stdin=state.stdin,
            stdout=state.stdout,
            stderr=state.stderr,
            exited=state.exited,
        )

    def _forget_unsent_spawn(
        self,
        request_id: BrokerRequestId,
        process_id: BrokerProcessId,
        waiter: asyncio.Future[ProcessSpawned],
        exited: asyncio.Future[ExitOutcome],
    ) -> None:
        self._spawn_waiters.pop(str(request_id), None)
        self._processes.pop(str(process_id), None)
        _release_unpublished_future(waiter)
        _release_unpublished_future(exited)

    def _start_spawn_cleanup(
        self, awaitable: Coroutine[object, object, None]
    ) -> asyncio.Task[None]:
        cleanup = asyncio.create_task(awaitable)
        self._spawn_cleanup_tasks.add(cleanup)
        cleanup.add_done_callback(self._spawn_cleanup_done)
        return cleanup

    async def _end_abandoned_spawn(
        self,
        request_id: BrokerRequestId,
        process_id: BrokerProcessId,
        waiter: asyncio.Future[ProcessSpawned],
        exited: asyncio.Future[ExitOutcome],
        descriptors: tuple[int, ...],
    ) -> None:
        """End a process whose start nobody waits for any more.

        No caller waits here, so this has no limit of its own: it lasts until
        the broker answers, fails or closes.
        """
        self._kill_unwanted(process_id)
        try:
            await asyncio.shield(waiter)
            self._kill_unwanted(process_id)
            await asyncio.shield(exited)
        except ProcessBrokerError:
            # The command never ran, or the broker's own end took it along.
            return
        finally:
            self._release_unpublished_spawn(request_id, waiter, exited, descriptors)

    def _kill_unwanted(self, process_id: BrokerProcessId) -> None:
        self.signal_nowait(process_id, signal.SIGKILL, process_group=True)

    def _release_unpublished_spawn(
        self,
        request_id: BrokerRequestId,
        waiter: asyncio.Future[ProcessSpawned],
        exited: asyncio.Future[ExitOutcome],
        descriptors: tuple[int, ...],
    ) -> None:
        _release_unpublished_future(waiter)
        _release_unpublished_future(exited)
        self._spawn_descriptors.pop(str(request_id), None)
        for descriptor in descriptors:
            os.close(descriptor)

    async def _cancel_spawn(
        self,
        request_id: BrokerRequestId,
        process_id: BrokerProcessId,
        waiter: asyncio.Future[ProcessSpawned],
        exited: asyncio.Future[ExitOutcome],
        descriptors: tuple[int, ...],
    ) -> None:
        awaited = "spawn acknowledgement"
        try:
            async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
                await asyncio.shield(waiter)
                self._kill_unwanted(process_id)
                awaited = "killed child exit"
                await asyncio.shield(exited)
        except ProcessSpawnError:
            return
        except (TimeoutError, ProcessBrokerError) as error:
            self._fail(
                ProcessBrokerLost(
                    "ProcessBroker.spawn: cancelled acquisition could not confirm "
                    f"child release; broker_pid={self._process.pid!r} "
                    f"process_id={process_id!r} awaited={awaited!r} "
                    f"error={type(error).__qualname__}"
                )
            )
        finally:
            self._release_unpublished_spawn(request_id, waiter, exited, descriptors)

    def _spawn_cleanup_done(self, task: asyncio.Task[None]) -> None:
        self._spawn_cleanup_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    async def write_stdin(
        self,
        process_id: BrokerProcessId,
        data: bytes,
        *,
        eof: bool,
    ) -> None:
        self._raise_if_failed("ProcessBroker.write_stdin")
        state = self._processes.get(str(process_id))
        if state is None or state.input_lock is None:
            raise BrokenPipeError(f"process stdin is closed: {process_id}")
        input_lock = state.input_lock
        await input_lock.acquire()
        try:
            self._raise_if_failed("ProcessBroker.write_stdin")
        except BaseException:
            input_lock.release()
            raise
        delivery = asyncio.create_task(self._deliver_input(process_id, data, eof=eof))
        self._input_tasks.add(delivery)
        delivery.add_done_callback(self._input_closed)
        try:
            await asyncio.shield(delivery)
        finally:
            delivery.add_done_callback(lambda _task: input_lock.release())

    async def _deliver_input(
        self, process_id: BrokerProcessId, data: bytes, *, eof: bool
    ) -> None:
        try:
            offsets = range(0, len(data), PROCESS_STREAM_CHUNK_BYTES) if data else (0,)
            for offset in offsets:
                payload = data[offset : offset + PROCESS_STREAM_CHUNK_BYTES]
                request_id = BrokerRequestId(uuid4().hex)
                drained: asyncio.Future[None] = (
                    asyncio.get_running_loop().create_future()
                )
                self._input_waiters[str(request_id)] = drained
                try:
                    await self._requests.put(
                        ProcessStdin(
                            process_id=process_id,
                            request_id=request_id,
                            data=base64.b64encode(payload).decode("ascii"),
                            eof=eof and offset + len(payload) >= len(data),
                        )
                    )
                    self._request_ready.set()
                    await asyncio.shield(drained)
                finally:
                    self._input_waiters.pop(str(request_id), None)
        except BrokenPipeError:
            raise

    def _start_input_close(
        self, process_id: BrokerProcessId, data: bytes
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(self.write_stdin(process_id, data, eof=True))
        self._input_tasks.add(task)
        task.add_done_callback(self._input_closed)
        return task

    def _input_closed(self, task: asyncio.Task[None]) -> None:
        self._input_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _control_nowait(self, request: BrokerRequest) -> None:
        if self._closing or self._failure is not None:
            return
        if isinstance(request, ProcessOutputCredit):
            key = (request.process_id, request.channel)
            self._output_grants[key] = self._output_grants.get(key, 0) + request.size
        else:
            self._controls.append(request)
        self._request_ready.set()

    def signal_nowait(
        self,
        process_id: BrokerProcessId,
        signal_number: int,
        *,
        process_group: bool,
    ) -> None:
        if self._failure is not None:
            return
        self._control_nowait(
            SignalProcess(
                process_id=process_id,
                signal_number=signal_number,
                process_group=process_group,
            )
        )

    async def _writer_loop(self) -> None:
        try:
            while True:
                await self._request_ready.wait()
                if self._controls:
                    request = self._controls.popleft()
                elif self._output_grants:
                    (process_id, channel), size = self._output_grants.popitem()
                    request = ProcessOutputCredit(
                        process_id=process_id, channel=channel, size=size
                    )
                elif not self._requests.empty():
                    request = self._requests.get_nowait()
                    self._requests.task_done()
                else:
                    self._request_ready.clear()
                    continue
                try:
                    if (
                        isinstance(request, SpawnProcess)
                        and request.inherited_descriptors
                    ):
                        descriptors = array.array(
                            "i", self._spawn_descriptors[str(request.request_id)]
                        )
                        await asyncio.to_thread(
                            self._descriptor_socket.sendmsg,
                            [str(request.request_id).encode("ascii")],
                            [(socket.SOL_SOCKET, socket.SCM_RIGHTS, descriptors)],
                        )
                    self._stdin.write(request.model_dump_json().encode("utf-8") + b"\n")
                    await self._stdin.drain()
                finally:
                    if (
                        not self._controls
                        and not self._output_grants
                        and self._requests.empty()
                    ):
                        self._request_ready.clear()
                if isinstance(request, BrokerShutdown):
                    return
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError):
                raise
            self._fail(
                ProcessBrokerLost(
                    "ProcessBroker._writer_loop: process broker request failed; "
                    f"pid={self._process.pid!r} "
                    f"cause={type(error).__qualname__}: {error}"
                )
            )

    async def _reader_loop(self) -> None:
        try:
            while line := await self._stdout.readline():
                response = BROKER_RESPONSE_ADAPTER.validate_json(line)
                self._dispatch(response)
            if not self._closing:
                await self._fail_from_exit()
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError):
                raise
            self._fail(
                ProcessBrokerLost(
                    "ProcessBroker._reader_loop: process broker response failed; "
                    f"pid={self._process.pid!r} cause={type(error).__qualname__}: {error}"
                )
            )

    def _dispatch(
        self,
        response: ProcessSpawned
        | ProcessSpawnFailed
        | ProcessAcquired
        | ProcessStdinDrained
        | ProcessOutput
        | ProcessExited
        | BrokerReady,
    ) -> None:
        if isinstance(response, ProcessAcquired):
            state = self._processes.get(str(response.process_id))
            if state is not None:
                state.identity = capture_process_identity(response.pid)
                if self._record_task is None or state.identity is None:
                    self._let_run(response.process_id, state)
                else:
                    self._running_changed.set()
            return
        if isinstance(response, ProcessSpawned):
            state = self._processes.get(str(response.process_id))
            if state is not None and state.identity is None:
                raise ProcessBrokerError(
                    "process spawn completed before Host acquired its identity"
                )
            waiter = self._spawn_waiters.pop(str(response.request_id), None)
            if waiter is not None and not waiter.done():
                waiter.set_result(response)
            return
        if isinstance(response, ProcessStdinDrained):
            drained = self._input_waiters.get(str(response.request_id))
            if drained is not None and not drained.done():
                if response.error is None:
                    drained.set_result(None)
                else:
                    drained.set_exception(BrokenPipeError(response.error))
            return
        if isinstance(response, ProcessSpawnFailed):
            waiter = self._spawn_waiters.pop(str(response.request_id), None)
            self._processes.pop(str(response.process_id), None)
            if waiter is not None and not waiter.done():
                waiter.set_exception(
                    ProcessSpawnError(
                        "ProcessBroker.spawn: child exec failed; "
                        f"process_id={response.process_id!r} "
                        f"error_type={response.error_type!r} reason={response.reason!r}"
                    )
                )
            return
        if isinstance(response, ProcessOutput):
            self._dispatch_output(response)
            return
        if isinstance(response, ProcessExited):
            state = self._processes.get(str(response.process_id))
            if state is not None and not state.exited.done():
                state.exited.set_result(
                    ExitOutcome(
                        returncode=response.returncode,
                        reap_source=response.reap_source,
                    )
                )
                self._running_changed.set()
                if state.output_pending == 0:
                    self._processes.pop(str(response.process_id), None)
            return
        raise ProcessBrokerError(
            "ProcessBroker._dispatch: unexpected broker response after readiness; "
            f"actual_type={type(response).__qualname__!r}"
        )

    def _let_run(self, process_id: BrokerProcessId, state: _ProcessState) -> None:
        if state.abandoned:
            self._kill_unwanted(process_id)
        else:
            state.released_to_run = True
            self._control_nowait(ConfirmProcess(process_id=process_id))

    async def _record_loop(self, record: ProcessRecord) -> None:
        """Record the processes there are, then let the new ones of them run."""

        capacity = CapacityLimiter(1)
        while True:
            await self._running_changed.wait()
            self._running_changed.clear()
            running = {
                process_id: (state, state.identity)
                for process_id, state in self._processes.items()
                if state.identity is not None and not state.exited.done()
            }
            failure: Exception | None = None
            try:
                await to_thread.run_sync(
                    record.keep,
                    tuple(identity for _state, identity in running.values()),
                    limiter=capacity,
                )
            except Exception as error:
                logger.exception("[process_broker] the processes are not recorded")
                failure = error
            for name, (state, _identity) in running.items():
                if state.released_to_run:
                    continue
                process_id = BrokerProcessId(name)
                if failure is None:
                    self._let_run(process_id, state)
                else:
                    self._refuse_unrecorded(process_id, state, failure)

    def _refuse_unrecorded(
        self, process_id: BrokerProcessId, state: _ProcessState, failure: Exception
    ) -> None:
        self._kill_unwanted(process_id)
        if not state.started.done():
            state.started.set_exception(
                ProcessSpawnError(
                    "ProcessBroker.spawn: the process could not be recorded, so it "
                    f"did not run; process_id={process_id!r} "
                    f"cause={type(failure).__name__}: {failure}"
                )
            )

    def _dispatch_output(self, response: ProcessOutput) -> None:
        state = self._processes.get(str(response.process_id))
        if state is None:
            return
        reader = (
            state.stdout
            if response.channel is ProcessOutputChannel.STDOUT
            else state.stderr
        )
        if reader is None:
            return
        data = base64.b64decode(response.data, validate=True)
        if data:
            reader.feed_data(data)
        if response.eof:
            reader.feed_eof()
            state.output_pending -= 1
            if state.output_pending == 0 and state.exited.done():
                self._processes.pop(str(response.process_id), None)

    async def _stderr_loop(self) -> None:
        while line := await self._stderr.readline():
            logger.error(
                "[process_broker] " + line.decode("utf-8", errors="replace").rstrip()
            )

    async def _fail_from_exit(self) -> None:
        returncode = await self._process.wait()
        # The one line that says the broker itself is gone, apart from the
        # failures of the work it carried; the owner it reports to is the
        # Host's restart path.
        host_restarts = not self._closing and self._on_lost is not None
        logger.bind(
            broker_pid=self._process.pid,
            returncode=returncode,
            host_restarts=host_restarts,
        ).error(
            "[process_broker] the process broker exited; pid={} returncode={} "
            "host_restarts={}",
            self._process.pid,
            returncode,
            host_restarts,
        )
        self._fail(
            ProcessBrokerLost(
                "ProcessBroker._reader_loop: process broker exited; "
                f"pid={self._process.pid!r} returncode={returncode!r}"
            )
        )
        if self._loss_cleanup_task is not None:
            await asyncio.shield(self._loss_cleanup_task)

    async def _cleanup_after_failure(self) -> None:
        await to_thread.run_sync(
            self._kill_broker_process_group, limiter=self._scan_capacity
        )
        async with asyncio.timeout(LAUNCH_BACKSTOP_SECONDS):
            await asyncio.gather(
                *(
                    release_owned_session(
                        state.identity,
                        self._release_identities,
                        scan_capacity=self._scan_capacity,
                    )
                    for state in self._processes.values()
                    if state.identity is not None
                )
            )
            await asyncio.gather(
                *(
                    wait_for_process_identity_exit(identity)
                    for identity in self._release_identities
                )
            )

    def _kill_broker_process_group(self) -> None:
        """Signal retained sessions and launchers that have not left our group."""
        for state in tuple(self._processes.values()):
            if state.identity is None:
                continue
            with suppress(ProcessLookupError, PermissionError):
                self._release_identities.update(kill_owned_session(state.identity))
        self._kill_known_leaders()

    def _kill_known_leaders(self) -> None:
        for state in tuple(self._processes.values()):
            if state.identity is None:
                continue
            current_leader = capture_process_identity(state.identity.pid)
            if current_leader is None or current_leader == state.identity:
                with suppress(ProcessLookupError, PermissionError):
                    signal_group_or_leader(
                        state.identity.pid, state.identity.pid, signal.SIGKILL
                    )
        current_broker = capture_process_identity(self._process.pid)
        if current_broker is None or current_broker == self._identity:
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(self._process.pid, signal.SIGKILL)

    def _fail(self, failure: ProcessBrokerLost) -> None:
        if self._failure is not None:
            return
        self._failure = failure
        if not self._closing and self._on_lost is not None:
            self._on_lost(failure)
        self._requests.shutdown(immediate=True)
        for waiter in tuple(self._spawn_waiters.values()):
            if not waiter.done():
                waiter.set_exception(failure)
        self._spawn_waiters.clear()
        for waiter in self._input_waiters.values():
            if not waiter.done():
                waiter.set_exception(failure)
        for state in tuple(self._processes.values()):
            if not state.exited.done():
                state.exited.set_exception(failure)
            if state.stdout is not None:
                state.stdout.set_exception(failure)
            if state.stderr is not None:
                state.stderr.set_exception(failure)
        self._kill_known_leaders()
        self._loss_cleanup_task = asyncio.create_task(
            self._cleanup_after_failure(), name="process-broker-lost-workloads"
        )
        self._loss_cleanup_task.add_done_callback(self._loss_cleanup_done)

    @staticmethod
    def _loss_cleanup_done(task: asyncio.Task[None]) -> None:
        if not task.cancelled():
            task.exception()

    def _raise_if_failed(self, location: str) -> None:
        if self._failure is not None:
            raise ProcessBrokerLost(
                f"{location}: process broker is unavailable"
            ) from self._failure
        if self._closing:
            raise ProcessBrokerLost(f"{location}: process broker is closing")

    async def kill_for_test(self) -> None:
        self._process.kill()
        await self._process.wait()
        if self._reader_task is not None:
            await self._reader_task

    def unreleased_identities(self) -> tuple[ProcessIdentity, ...]:
        identities = set(self._release_identities)
        if self._identity is not None:
            identities.add(self._identity)
        identities.update(
            state.identity
            for state in self._processes.values()
            if state.identity is not None
        )
        return tuple(
            sorted(
                (
                    identity
                    for identity in identities
                    if process_identity_still_alive(identity)
                ),
                key=lambda identity: identity.pid,
            )
        )

    def snapshot_release_identities(self) -> tuple[ProcessIdentity, ...]:
        for state in self._processes.values():
            if state.identity is not None:
                self._release_identities.update(owned_session_members(state.identity))
        return self.unreleased_identities()

    async def aclose(self, *, timeout: float = 10.0) -> None:
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(
                self._close(timeout), name="process-broker-close"
            )
        with CancelScope(shield=True):
            await asyncio.shield(self._close_task)

    async def _close(self, timeout: float) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        local_tasks: list[asyncio.Task[object]] = []
        try:
            async with asyncio.timeout(timeout):
                if self._process.returncode is None and self._failure is None:
                    if self._writer_task is None:
                        self._process.terminate()
                    else:
                        self._controls.appendleft(BrokerShutdown())
                        self._request_ready.set()
                        await asyncio.shield(self._writer_task)
                    process_wait = asyncio.create_task(self._process.wait())
                    local_tasks.append(process_wait)
                    await asyncio.shield(process_wait)
                for task in (self._reader_task, self._stderr_task):
                    if task is not None:
                        await asyncio.shield(task)
                self._stdin.close()
                stdin_closed = asyncio.create_task(self._stdin.wait_closed())
                local_tasks.append(stdin_closed)
                await asyncio.shield(stdin_closed)
        except (TimeoutError, BrokenPipeError, ConnectionResetError):
            self._kill_known_leaders()
        finally:
            self._fail(
                ProcessBrokerLost("ProcessBroker.aclose: process broker is closed")
            )
            tasks = tuple(
                task
                for task in (
                    self._writer_task,
                    self._reader_task,
                    self._stderr_task,
                    self._record_task,
                    *self._input_tasks,
                    *self._spawn_cleanup_tasks,
                    *local_tasks,
                )
                if task is not None
            )
            for task in tasks:
                task.cancel()
            self._stdin.close()
            self._descriptor_socket.close()
            remaining = deadline - asyncio.get_running_loop().time()
            joins = (
                (*tasks, self._loss_cleanup_task)
                if self._loss_cleanup_task is not None
                else tasks
            )
            if remaining > 0 and joins:
                done, _pending = await asyncio.wait(joins, timeout=remaining)
                for task in done:
                    if not task.cancelled():
                        task.exception()


__all__ = [
    "BrokerProcessInput",
    "BrokerSpawnedProcess",
    "BrokerStartFailure",
    "ExitOutcome",
    "ProcessBroker",
    "ProcessBrokerError",
    "ProcessBrokerLost",
    "ProcessBrokerStartFailed",
    "ProcessRecord",
    "ProcessSpawnError",
    "ProcessStartUnanswered",
]
