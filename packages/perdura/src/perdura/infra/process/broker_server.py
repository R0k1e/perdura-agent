from __future__ import annotations

import array
import asyncio
import base64
import contextlib
import os
import signal
import socket
import sys
from collections.abc import Coroutine

from anyio import CapacityLimiter
from perdura.infra.process.descriptor_tokens import substitute_descriptor_tokens
from perdura.infra.process.parent_death import arm_parent_death_signal
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.infra.process.process_session import (
    release_owned_session,
    signal_owned_session,
)
from perdura.infra.process.protocol import (
    BROKER_REQUEST_ADAPTER,
    PROCESS_OUTPUT_WINDOW_BYTES,
    PROCESS_STREAM_CHUNK_BYTES,
    BrokerProcessId,
    BrokerRequest,
    BrokerShutdown,
    ConfirmProcess,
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
from perdura.infra.runtime.stop_budget import HOST_STOP_ESCALATION_RESERVE_SECONDS

_OUTPUT_CHUNK_BYTES = 16 * 1024
_BROKER_PROTOCOL_LIMIT_BYTES = 4 * 1024 * 1024

# How long BrokerServer waits for a fresh answer from asyncio's own child-exit
# notification before independently re-checking whether the process is still
# alive at all. Not a deadline on the process itself -- a process the check
# confirms is still alive re-arms this with no total ceiling, exactly as a
# healthy long-running Task's sandbox is allowed to run indefinitely.
_EXIT_LIVENESS_POLL_INTERVAL_S = 30.0


class _WorkloadProtocol(asyncio.subprocess.SubprocessStreamProtocol):
    def __init__(self, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(limit=PROCESS_OUTPUT_WINDOW_BYTES, loop=loop)
        self.leader_exited: asyncio.Future[None] = loop.create_future()

    def process_exited(self) -> None:
        super().process_exited()
        if not self.leader_exited.done():
            self.leader_exited.set_result(None)


async def _open_standard_streams() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=_BROKER_PROTOCOL_LIMIT_BYTES)
    reader_protocol = asyncio.StreamReaderProtocol(reader)
    await loop.connect_read_pipe(lambda: reader_protocol, sys.stdin.buffer)
    write_protocol = asyncio.streams.FlowControlMixin(loop=loop)
    transport, _ = await loop.connect_write_pipe(
        lambda: write_protocol, sys.stdout.buffer
    )
    writer = asyncio.StreamWriter(transport, write_protocol, None, loop)
    return reader, writer


def _stdio_value(mode: ProcessStreamMode, inherited: int) -> int:
    if mode is ProcessStreamMode.PIPE:
        return asyncio.subprocess.PIPE
    if mode is ProcessStreamMode.DEVNULL:
        return asyncio.subprocess.DEVNULL
    if mode is ProcessStreamMode.STDOUT:
        return asyncio.subprocess.STDOUT
    return inherited


async def _receive_parent_descriptors(
    request: SpawnProcess, descriptor_socket: socket.socket
) -> tuple[tuple[int, int], ...]:
    if not request.inherited_descriptors:
        return ()
    ancillary_size = socket.CMSG_SPACE(
        len(request.inherited_descriptors) * array.array("i").itemsize
    )
    loop = asyncio.get_running_loop()
    received_message: asyncio.Future[
        tuple[bytes, list[tuple[int, int, bytes]], int, object]
    ] = loop.create_future()

    def _receive() -> None:
        try:
            message = descriptor_socket.recvmsg(128, ancillary_size)
        except BlockingIOError:
            return
        except BaseException as error:
            loop.remove_reader(descriptor_socket.fileno())
            received_message.set_exception(error)
            return
        loop.remove_reader(descriptor_socket.fileno())
        received_message.set_result(message)

    descriptor_socket.setblocking(False)
    loop.add_reader(descriptor_socket.fileno(), _receive)
    try:
        payload, ancillary, _flags, _address = await received_message
    finally:
        loop.remove_reader(descriptor_socket.fileno())
    if payload.decode("ascii") != str(request.request_id):
        raise RuntimeError(
            "broker_server._receive_parent_descriptors: descriptor request mismatch; "
            f"expected={request.request_id!r} actual={payload!r}"
        )
    received = array.array("i")
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            received.frombytes(data[: len(data) - (len(data) % received.itemsize)])
    if len(received) != len(request.inherited_descriptors):
        raise RuntimeError(
            "broker_server._receive_parent_descriptors: descriptor count mismatch; "
            f"process_id={request.process_id!r} "
            f"expected={len(request.inherited_descriptors)} actual={len(received)}"
        )
    return tuple(zip(received, request.inherited_descriptors, strict=True))


class BrokerServer:
    def __init__(
        self,
        writer: asyncio.StreamWriter,
        descriptor_socket: socket.socket,
        inherited_standard_streams: tuple[int, int, int],
    ) -> None:
        self._writer = writer
        self._write_lock = asyncio.Lock()
        self._descriptor_socket = descriptor_socket
        self._inherited_standard_streams = inherited_standard_streams
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        # Captured once at spawn so a later exit-detection fallback can tell a
        # genuinely-gone process from an unrelated one that reused its pid.
        self._process_identities: dict[str, ProcessIdentity] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._failure: BaseException | None = None
        self._failure_ready = asyncio.Event()
        self._stdin_queues: dict[str, asyncio.Queue[ProcessStdin]] = {}
        self._stdin_tasks: dict[str, asyncio.Task[None]] = {}
        self._process_transports: dict[str, asyncio.SubprocessTransport] = {}
        self._leader_exits: dict[str, asyncio.Future[None]] = {}
        self._pumps: dict[str, tuple[asyncio.Task[None], ...]] = {}
        self._spawn_gates: dict[str, int] = {}
        self._launch_tasks: set[asyncio.Task[None]] = set()
        self._scan_capacity = CapacityLimiter(1)
        self._output_credits: dict[tuple[str, ProcessOutputChannel], int] = {}
        self._output_ready: dict[tuple[str, ProcessOutputChannel], asyncio.Event] = {}

    async def send(
        self,
        response: ProcessAcquired
        | ProcessSpawned
        | ProcessSpawnFailed
        | ProcessStdinDrained
        | ProcessOutput
        | ProcessExited,
    ) -> None:
        payload = response.model_dump_json().encode("utf-8") + b"\n"
        async with self._write_lock:
            self._writer.write(payload)
            await self._writer.drain()

    async def handle(self, request: BrokerRequest) -> bool:
        """Serve one request; only a shutdown request ends the service.

        An operating-system failure while serving a request about one child is
        that child's failure: it is reported and every other child keeps its
        broker. The broker is the only process that can reap them.
        """
        if isinstance(request, BrokerShutdown):
            return False
        try:
            if isinstance(request, SpawnProcess):
                await self._spawn(request)
            elif isinstance(request, ConfirmProcess):
                gate = self._spawn_gates.pop(str(request.process_id), None)
                if gate is not None:
                    try:
                        os.write(gate, b"x")
                    finally:
                        os.close(gate)
            elif isinstance(request, ProcessStdin):
                queue = self._stdin_queues.get(str(request.process_id))
                if queue is None:
                    await self.send(
                        ProcessStdinDrained(
                            request_id=request.request_id,
                            error="process stdin is closed",
                        )
                    )
                else:
                    queue.put_nowait(request)
            elif isinstance(request, ProcessOutputCredit):
                key = (str(request.process_id), request.channel)
                if key in self._output_credits:
                    self._output_credits[key] = min(
                        PROCESS_OUTPUT_WINDOW_BYTES,
                        self._output_credits[key] + request.size,
                    )
                    self._output_ready[key].set()
            elif isinstance(request, SignalProcess):
                self._signal(request)
            else:
                raise TypeError(
                    "broker_server.BrokerServer.handle: unsupported request; "
                    f"actual_type={type(request).__qualname__!r}"
                )
        except OSError as error:
            process = self._processes.get(str(request.process_id))
            print(
                "[broker_server] request failed for one child; the broker keeps "
                f"serving; kind={request.kind.value} "
                f"process_id={request.process_id!s} "
                f"pid={None if process is None else process.pid!r} "
                f"errno={error.errno!r} error={type(error).__qualname__}: {error}",
                file=sys.stderr,
            )
        return True

    async def _spawn(self, request: SpawnProcess) -> None:
        descriptor_pairs: tuple[tuple[int, int], ...] = ()
        launch_descriptors: list[int] = []
        try:
            descriptor_pairs = await _receive_parent_descriptors(
                request, self._descriptor_socket
            )
            export_descriptor = next(
                (
                    source
                    for source, target in descriptor_pairs
                    if target == request.bootstrap_view_export_descriptor
                ),
                None,
            )
            source_descriptors = tuple(
                source
                for source, target in descriptor_pairs
                if target != request.bootstrap_view_export_descriptor
            )
            cwd_descriptor = next(
                (
                    source
                    for source, target in descriptor_pairs
                    if target == request.cwd_descriptor
                ),
                None,
            )
            # argv names descriptors by the number they had where the request was
            # built; here they have ours. Rewriting the reference is what removes
            # the need for anything to run between fork and exec.
            argv = substitute_descriptor_tokens(
                request.argv,
                {target: source for source, target in descriptor_pairs},
            )
            gate_read, gate_write = os.pipe()
            launch_descriptors.extend((gate_read, gate_write))
            status_read, status_write = os.pipe()
            launch_descriptors.extend((status_read, status_write))
            loop = asyncio.get_running_loop()
            protocol = _WorkloadProtocol(loop)
            transport, _ = await loop.subprocess_exec(
                lambda: protocol,
                sys.executable,
                "-I",
                "-S",
                os.path.join(os.path.dirname(__file__), "workload_entry.py"),
                str(gate_read),
                str(status_write),
                "-" if cwd_descriptor is None else str(cwd_descriptor),
                *argv,
                cwd=request.cwd,
                env=(
                    None if request.environment is None else dict(request.environment)
                ),
                stdin=_stdio_value(request.stdin, self._inherited_standard_streams[0]),
                stdout=(
                    export_descriptor
                    if export_descriptor is not None
                    else _stdio_value(
                        request.stdout, self._inherited_standard_streams[1]
                    )
                ),
                stderr=_stdio_value(
                    request.stderr, self._inherited_standard_streams[2]
                ),
                start_new_session=False,
                pass_fds=(*source_descriptors, gate_read, status_write),
            )
            process = asyncio.subprocess.Process(transport, protocol, loop)
        except BaseException as error:
            for descriptor in launch_descriptors:
                os.close(descriptor)
            try:
                if not isinstance(error, Exception):
                    raise
                await self.send(
                    ProcessSpawnFailed(
                        request_id=request.request_id,
                        process_id=request.process_id,
                        error_type=type(error).__qualname__,
                        reason=str(error),
                    )
                )
            finally:
                for source, _target in descriptor_pairs:
                    os.close(source)
            return
        for source, _target in descriptor_pairs:
            os.close(source)
        os.close(gate_read)
        os.close(status_write)
        self._processes[str(request.process_id)] = process
        self._process_transports[str(request.process_id)] = transport
        self._leader_exits[str(request.process_id)] = protocol.leader_exited
        self._spawn_gates[str(request.process_id)] = gate_write
        identity = capture_process_identity(process.pid)
        if identity is not None:
            self._process_identities[str(request.process_id)] = identity
        if process.stdin is not None:
            self._stdin_queues[str(request.process_id)] = asyncio.Queue(1)
            self._stdin_tasks[str(request.process_id)] = self._start_task(
                self._deliver_stdin(request.process_id)
            )
        for channel in (ProcessOutputChannel.STDOUT, ProcessOutputChannel.STDERR):
            key = (str(request.process_id), channel)
            self._output_credits[key] = PROCESS_OUTPUT_WINDOW_BYTES
            self._output_ready[key] = asyncio.Event()
        await self.send(ProcessAcquired(process_id=request.process_id, pid=process.pid))
        launch_task = self._start_task(
            self._finish_spawn(request, process, identity, status_read)
        )
        self._launch_tasks.add(launch_task)
        launch_task.add_done_callback(self._launch_tasks.discard)

    async def _finish_spawn(
        self,
        request: SpawnProcess,
        process: asyncio.subprocess.Process,
        identity: ProcessIdentity | None,
        status_descriptor: int,
    ) -> None:
        status = await self._launch_status(status_descriptor)
        if status == b"ready\n":
            await self.send(
                ProcessSpawned(
                    request_id=request.request_id,
                    process_id=request.process_id,
                    pid=process.pid,
                )
            )
        else:
            failure_payload = status.removeprefix(b"ready\n")
            if failure_payload:
                error_type, separator, reason = failure_payload.partition(b"\0")
                if not separator:
                    raise ValueError("workload launcher did not report an exec outcome")
                failure = ProcessSpawnFailed(
                    request_id=request.request_id,
                    process_id=request.process_id,
                    error_type=error_type.decode("utf-8"),
                    reason=reason.decode("utf-8"),
                )
            else:
                failure = ProcessSpawnFailed(
                    request_id=request.request_id,
                    process_id=request.process_id,
                    error_type="RuntimeError",
                    reason="workload launcher exited before exec",
                )
            await self.send(failure)
        output_tasks: list[asyncio.Task[None]] = []
        if process.stdout is not None:
            output_tasks.append(
                self._start_task(
                    self._pump(
                        request.process_id, ProcessOutputChannel.STDOUT, process.stdout
                    )
                )
            )
        if process.stderr is not None:
            output_tasks.append(
                self._start_task(
                    self._pump(
                        request.process_id, ProcessOutputChannel.STDERR, process.stderr
                    )
                )
            )
        self._pumps[str(request.process_id)] = tuple(output_tasks)
        self._start_task(
            self._watch(request.process_id, process, tuple(output_tasks), identity)
        )

    @staticmethod
    async def _launch_status(descriptor: int) -> bytes:
        loop = asyncio.get_running_loop()
        completed: asyncio.Future[bytes] = loop.create_future()
        chunks = bytearray()
        os.set_blocking(descriptor, False)

        def receive() -> None:
            try:
                data = os.read(descriptor, 65536)
            except BlockingIOError:
                return
            if data:
                chunks.extend(data)
            else:
                loop.remove_reader(descriptor)
                completed.set_result(bytes(chunks))

        loop.add_reader(descriptor, receive)
        try:
            return await completed
        finally:
            loop.remove_reader(descriptor)
            os.close(descriptor)

    async def _deliver_stdin(self, process_id: BrokerProcessId) -> None:
        queue = self._stdin_queues[str(process_id)]
        while True:
            request = await queue.get()
            error: str | None = None
            try:
                await self._stdin(request)
            except (BrokenPipeError, ConnectionResetError) as failure:
                error = str(failure)
            await self.send(
                ProcessStdinDrained(request_id=request.request_id, error=error)
            )

    async def _stdin(self, request: ProcessStdin) -> None:
        process = self._processes.get(str(request.process_id))
        if process is None or process.stdin is None:
            return
        try:
            if request.data:
                data = base64.b64decode(request.data, validate=True)
                if len(data) > PROCESS_STREAM_CHUNK_BYTES:
                    raise ValueError("process stdin chunk exceeds its bounded window")
                process.stdin.write(data)
                await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            # The child closed its end or exited: its stdin is over either way.
            process.stdin.close()
            raise
        if request.eof:
            process.stdin.close()

    def _signal(self, request: SignalProcess) -> None:
        process = self._processes.get(str(request.process_id))
        if process is None:
            return
        if request.process_group:
            identity = self._process_identities.get(str(request.process_id))
            if identity is not None:
                signal_owned_session(identity, request.signal_number)
                return
        try:
            process.send_signal(request.signal_number)
        except ProcessLookupError:
            return

    async def _pump(
        self,
        process_id: BrokerProcessId,
        channel: ProcessOutputChannel,
        reader: asyncio.StreamReader,
    ) -> None:
        key = (str(process_id), channel)
        while True:
            ready = self._output_ready[key]
            while self._output_credits[key] == 0:
                ready.clear()
                await ready.wait()
            size = min(_OUTPUT_CHUNK_BYTES, self._output_credits[key])
            data = await reader.read(size)
            self._output_credits[key] -= len(data)
            await self.send(
                ProcessOutput(
                    process_id=process_id,
                    channel=channel,
                    data=base64.b64encode(data).decode("ascii"),
                    eof=not data,
                )
            )
            if not data:
                return

    def _diagnostic_snapshot(self) -> str:
        """Best-effort host context for a reap-fallback log line.

        Every source here is either already-tracked bookkeeping or a cheap
        platform read; a missing source (non-Linux `getloadavg`) reports
        `None` rather than failing the caller over telemetry.
        """
        try:
            host_load1 = os.getloadavg()[0]
        except OSError:
            host_load1 = None
        return f"sibling_live_count={len(self._processes)} host_load1={host_load1!r}"

    async def _await_exit_with_fallback(
        self,
        process: asyncio.subprocess.Process,
        identity: ProcessIdentity | None,
    ) -> tuple[int | None, ReapSource]:
        """Wait for `process` to exit, falling back to an identity check.

        `process.wait()` is created once and never cancelled: a fallback
        firing abandons waiting on it, not the wait itself, so a genuine (if
        late) answer from it is still observable afterward rather than lost
        to a cancellation racing the OS's own notification.
        """
        wait_task: asyncio.Task[int] = asyncio.ensure_future(process.wait())
        if identity is None:
            # No identity was ever captured (the pid vanished before this
            # could even snapshot it); there is nothing to re-check against,
            # so this can only ever wait on the primary path.
            return await wait_task, ReapSource.OS_WAIT
        while True:
            try:
                returncode = await asyncio.wait_for(
                    asyncio.shield(wait_task), timeout=_EXIT_LIVENESS_POLL_INTERVAL_S
                )
                return returncode, ReapSource.OS_WAIT
            except TimeoutError:
                if process_identity_still_alive(identity):
                    continue
                print(
                    "[broker_server] reap-fallback: process.wait() has not "
                    f"resolved but the process is confirmed gone; pid={identity.pid} "
                    f"{self._diagnostic_snapshot()}",
                    file=sys.stderr,
                )
                wait_task.add_done_callback(self._log_late_reap)
                return None, ReapSource.LIVENESS_FALLBACK

    @staticmethod
    def _log_late_reap(wait_task: asyncio.Task[int]) -> None:
        if wait_task.cancelled():
            return
        exception = wait_task.exception()
        if exception is not None:
            print(
                f"[broker_server] late-reap: the abandoned wait failed after "
                f"the fallback already fired: {exception!r}",
                file=sys.stderr,
            )
            return
        print(
            "[broker_server] late-reap: the primary reap arrived after the "
            f"fallback already fired; returncode={wait_task.result()!r} -- "
            "the primitive was slow, not permanently stuck.",
            file=sys.stderr,
        )

    async def _watch(
        self,
        process_id: BrokerProcessId,
        process: asyncio.subprocess.Process,
        output_tasks: tuple[asyncio.Task[None], ...],
        identity: ProcessIdentity | None,
    ) -> None:
        leader_exit = self._leader_exits.get(str(process_id))
        if leader_exit is not None:
            await asyncio.shield(leader_exit)
            if identity is not None:
                await release_owned_session(
                    identity, set(), scan_capacity=self._scan_capacity
                )
            returncode, reap_source = process.returncode, ReapSource.OS_WAIT
        else:
            returncode, reap_source = await self._await_exit_with_fallback(
                process, identity
            )
        if self._failure is None:
            await self.send(
                ProcessExited(
                    process_id=process_id,
                    returncode=returncode,
                    reap_source=reap_source,
                )
            )
        if output_tasks:
            await asyncio.gather(*output_tasks)
        self._processes.pop(str(process_id), None)
        self._process_identities.pop(str(process_id), None)
        self._process_transports.pop(str(process_id), None)
        self._leader_exits.pop(str(process_id), None)
        self._pumps.pop(str(process_id), None)
        input_task = self._stdin_tasks.pop(str(process_id), None)
        if input_task is not None:
            input_task.cancel()
            await asyncio.gather(input_task, return_exceptions=True)
        self._stdin_queues.pop(str(process_id), None)
        for channel in (ProcessOutputChannel.STDOUT, ProcessOutputChannel.STDERR):
            key = (str(process_id), channel)
            self._output_credits.pop(key, None)
            self._output_ready.pop(key, None)

    def _start_task(
        self, awaitable: Coroutine[object, object, None]
    ) -> asyncio.Task[None]:
        task = asyncio.create_task(awaitable)
        self._tasks.add(task)
        task.add_done_callback(self._task_finished)
        return task

    def _task_finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None and self._failure is None:
            self._failure = error
            self._failure_ready.set()

    async def wait_for_failure(self) -> None:
        await self._failure_ready.wait()
        if self._failure is None:
            raise RuntimeError("Broker failure notification requires its cause")
        raise self._failure

    async def close(self) -> None:
        for gate in self._spawn_gates.values():
            os.close(gate)
        self._spawn_gates.clear()
        for task in self._launch_tasks:
            task.cancel()
        for task in self._stdin_tasks.values():
            task.cancel()
        for pumps in self._pumps.values():
            for pump in pumps:
                pump.cancel()
        for transport in self._process_transports.values():
            for descriptor in (0, 1, 2):
                pipe = transport.get_pipe_transport(descriptor)
                if pipe is not None:
                    pipe.close()
        # Ask each owned session to exit, then kill only what is still alive.
        # TERM, KILL and the confirmed reap share one interval. The tail is
        # the reap, same as ManagedProcess: a child that ignores SIGTERM is
        # killed while time remains to observe that kill. The 30-second
        # liveness poll is not part of this interval, and a child that exits
        # on SIGTERM is not killed before its handler runs. An identity whose
        # exit was not observed stays owned; clearing it would report a clean
        # stop for a child this broker never reaped.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + HOST_STOP_ESCALATION_RESERVE_SECONDS
        reap_slice = min(HOST_STOP_ESCALATION_RESERVE_SECONDS / 4, 0.5)
        for process_id, process in tuple(self._processes.items()):
            self._signal_owned(process_id, process, signal.SIGTERM)
        await self._await_owned_exits(max(0.0, deadline - loop.time() - reap_slice))
        for process_id, process in tuple(self._processes.items()):
            if process.returncode is None:
                self._signal_owned(process_id, process, signal.SIGKILL)
        await self._await_owned_exits(max(0.0, deadline - loop.time()))
        await self._join_stop_tasks(deadline)
        self._forget_confirmed_exits()

    def _forget_confirmed_exits(self) -> None:
        """Drop bookkeeping only for a leader whose exit was observed.

        ``_watch`` already drops a child once it has published that exit.
        A leader that is still running, or whose exit future was cancelled,
        stays in the owned maps. Erasing it here would treat an unconfirmed
        child as a clean stop.
        """

        for process_id, process in tuple(self._processes.items()):
            leader = self._leader_exits.get(process_id)
            confirmed = process.returncode is not None or (
                leader is not None and leader.done() and not leader.cancelled()
            )
            if not confirmed:
                continue
            self._processes.pop(process_id, None)
            self._process_identities.pop(process_id, None)

    def _signal_owned(
        self,
        process_id: str,
        process: asyncio.subprocess.Process,
        signal_number: int,
    ) -> None:
        """Signal one owned session, or the leader when its identity is unknown."""

        identity = self._process_identities.get(process_id)
        if identity is not None:
            try:
                signal_owned_session(identity, signal_number)
            except PermissionError as error:
                print(
                    "[broker_server] could not signal a child while stopping; "
                    f"process_id={process_id} pid={process.pid!r} "
                    f"signal={signal_number!r} error={error}",
                    file=sys.stderr,
                )
            return
        try:
            if signal_number == signal.SIGKILL:
                process.kill()
            else:
                process.terminate()
        except ProcessLookupError:
            return
        except PermissionError as error:
            print(
                "[broker_server] could not signal a child while stopping; "
                f"process_id={process_id} pid={process.pid!r} "
                f"signal={signal_number!r} error={error}",
                file=sys.stderr,
            )

    async def _await_owned_exits(self, timeout: float) -> None:
        """Wait until owned leaders exit, or until ``timeout`` of the one interval."""

        if timeout <= 0:
            return
        leaders = [
            leader
            for process_id, process in self._processes.items()
            if process.returncode is None
            for leader in (self._leader_exits.get(process_id),)
            if leader is not None and not leader.done()
        ]
        if leaders:
            await asyncio.wait(leaders, timeout=timeout)

    async def _join_stop_tasks(self, deadline: float) -> None:
        """Let exit watches publish, then stop waiting when the interval is spent."""

        tasks = tuple(self._tasks)
        if not tasks:
            return
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            return
        _done, pending = await asyncio.wait(tasks, timeout=remaining)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


async def _serve(reader: asyncio.StreamReader, server: BrokerServer) -> None:
    while line := await reader.readline():
        request = BROKER_REQUEST_ADAPTER.validate_json(line)
        if not await server.handle(request):
            return


async def _run() -> None:
    if len(sys.argv) != 5:
        raise RuntimeError(
            "broker_server._run: expected descriptor socket and three standard "
            f"stream descriptors; argv={sys.argv!r}"
        )
    descriptor_socket = socket.socket(fileno=int(sys.argv[1]))
    inherited_standard_streams = (int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]))
    reader, writer = await _open_standard_streams()
    writer.write(b'{"kind":"ready"}\n')
    await writer.drain()
    server = BrokerServer(writer, descriptor_socket, inherited_standard_streams)

    # A Host that dies without closing the control channel is still a Host whose
    # children must not survive it. SIGTERM rather than SIGKILL, because the
    # broker is the only process that can reap them.
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    with contextlib.suppress(NotImplementedError):
        loop.add_signal_handler(signal.SIGTERM, shutdown.set)

    serve_task = asyncio.create_task(_serve(reader, server), name="broker-serve")
    shutdown_task = asyncio.create_task(shutdown.wait(), name="broker-shutdown")
    failure_task = asyncio.create_task(server.wait_for_failure(), name="broker-failure")
    service_tasks = (serve_task, shutdown_task, failure_task)
    try:
        finished, _pending = await asyncio.wait(
            service_tasks, return_when=asyncio.FIRST_COMPLETED
        )
        for task in finished:
            task.result()
    finally:
        try:
            for task in service_tasks:
                task.cancel()
            await asyncio.gather(*service_tasks, return_exceptions=True)
        finally:
            # Also when serving raised: an unexpected exit is exactly when the
            # children still need their only reaper.
            await server.close()


def main() -> None:
    # Single-threaded, no fork in progress: the only safe moment to arm this.
    arm_parent_death_signal(signal.SIGTERM)
    asyncio.run(_run())


if __name__ == "__main__":
    main()
