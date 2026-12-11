"""Single resident-Host authority for workload process lifecycle."""

from __future__ import annotations

import asyncio
import signal
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from anyio import CancelScope, create_task_group
from loguru import logger
from perdura.infra.process.process_broker import (
    BrokerProcessInput,
    BrokerSpawnedProcess,
    ProcessBrokerLost,
)
from perdura.infra.process.process_liveness import (
    ProcessIdentity,
    capture_process_identity,
    process_identity_still_alive,
)
from perdura.infra.process.protocol import (
    BrokerProcessId,
    ManagedProcessKind,
    ProcessStreamMode,
    ReapSource,
)

# How much of one stream `communicate` reads before it hands the chunk on.
_READ_CHUNK_BYTES = 65536


def _stream_mode(value: int | None, *, stderr: bool = False) -> ProcessStreamMode:
    if value == asyncio.subprocess.PIPE:
        return ProcessStreamMode.PIPE
    if value == asyncio.subprocess.DEVNULL:
        return ProcessStreamMode.DEVNULL
    if stderr and value == asyncio.subprocess.STDOUT:
        return ProcessStreamMode.STDOUT
    if value is None:
        return ProcessStreamMode.INHERIT
    raise ValueError(
        "managed_process._stream_mode: unsupported standard-stream value; "
        f"value={value!r} stderr={stderr!r}"
    )


@dataclass(frozen=True)
class ProcessOutput:
    stdout: bytes
    stderr: bytes
    returncode: int | None


class ProcessBrokerPort(Protocol):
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
    ) -> BrokerSpawnedProcess: ...

    def signal_nowait(
        self,
        process_id: BrokerProcessId,
        signal_number: int,
        *,
        process_group: bool,
    ) -> None: ...


@runtime_checkable
class BootstrapExportBrokerPort(ProcessBrokerPort, Protocol):
    """The Host broker's distinct immutable-bootstrap export capability."""

    async def spawn_bootstrap(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        inherited_descriptors: tuple[int, ...],
        view_export: socket.socket,
    ) -> BrokerSpawnedProcess: ...


class ManagedProcess:
    def __init__(
        self,
        spawned: BrokerSpawnedProcess,
        *,
        kind: ManagedProcessKind,
        registry: ProcessRegistry,
        new_session: bool,
    ) -> None:
        self._process_id = spawned.process_id
        self._pid = spawned.pid
        self._identity = capture_process_identity(spawned.pid)
        self._stdin = spawned.stdin
        self._stdout = spawned.stdout
        self._stderr = spawned.stderr
        self._exited = spawned.exited
        self._kind = kind
        self._registry = registry
        self._new_session = new_session
        self._returncode: int | None = None
        self._reap_source: ReapSource | None = None
        self._finalized = False
        self._stop_requested = False
        self._exited.add_done_callback(self._release_confirmed_exit)

    @classmethod
    async def spawn(
        cls,
        argv: tuple[str, ...] | list[str],
        *,
        kind: ManagedProcessKind,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        new_session: bool = False,
        pass_fds: tuple[int, ...] = (),
        registry: ProcessRegistry,
        cwd_descriptor: int | None = None,
    ) -> ManagedProcess:
        return await registry.spawn(
            argv,
            kind=kind,
            cwd=cwd,
            env=env,
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            new_session=new_session,
            pass_fds=pass_fds,
            cwd_descriptor=cwd_descriptor,
        )

    @classmethod
    async def spawn_bootstrap(
        cls,
        argv: tuple[str, ...] | list[str],
        *,
        view_export: socket.socket,
        registry: ProcessRegistry,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> ManagedProcess:
        return await registry.spawn_bootstrap(
            argv, view_export=view_export, cwd=cwd, env=env, pass_fds=pass_fds
        )

    @property
    def process_id(self) -> BrokerProcessId:
        return self._process_id

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def identity(self) -> ProcessIdentity | None:
        """The kernel identity captured by this spawn's actual process owner."""
        return self._identity

    @property
    def kind(self) -> ManagedProcessKind:
        return self._kind

    def _release_confirmed_exit(self, _future: object) -> None:
        """Drop a process once its exit is confirmed.

        A stop that loses the race with the deadline leaves the identity
        registered. Confirmation, including a broker loss after the process
        is already gone, does not.
        """

        if self._exit_confirmed:
            self._registry.unregister(self)

    def _peek_exit_outcome(self) -> None:
        """Cache the exit outcome once ``self._exited`` has one, without awaiting.

        Shared by ``returncode`` and ``reap_source`` so a caller that reads
        either property without ever calling ``wait()`` (e.g. after polling
        ``is_alive``) still sees a resolved outcome, and the two fields are
        always unpacked from the one bundled value together.
        """
        if self._reap_source is not None:
            return
        if not self._exited.done() or self._exited.cancelled():
            return
        if self._exited.exception() is not None:
            return
        outcome = self._exited.result()
        self._returncode = outcome.returncode
        self._reap_source = outcome.reap_source

    @property
    def returncode(self) -> int | None:
        self._peek_exit_outcome()
        return self._returncode

    @property
    def reap_source(self) -> ReapSource | None:
        """How this process's exit was learned; ``None`` until it has one.

        Diagnostic only -- always ``ReapSource.OS_WAIT`` for the ordinary
        path; ``ReapSource.LIVENESS_FALLBACK`` names the exceptional one
        where the OS's own reap never resolved and an independent liveness
        check confirmed the process was gone anyway.
        """
        self._peek_exit_outcome()
        return self._reap_source

    @property
    def stop_requested(self) -> bool:
        """Whether the owner asked this process to stop, through ``terminate``
        or ``hard_kill``.

        A reader of the process's output that sees it end can tell the owner's
        stop from a death nobody asked for.
        """
        return self._stop_requested

    @property
    def is_alive(self) -> bool:
        return not self._finalized and not self._exit_confirmed

    @property
    def _exit_confirmed(self) -> bool:
        if not self._exited.done() or self._exited.cancelled():
            return False
        if self._exited.exception() is None:
            return True
        return self._identity is not None and not process_identity_still_alive(
            self._identity
        )

    @property
    def stdin(self) -> BrokerProcessInput | None:
        return self._stdin

    @property
    def stdout(self) -> asyncio.StreamReader | None:
        return self._stdout

    @property
    def stderr(self) -> asyncio.StreamReader | None:
        return self._stderr

    async def wait(self, timeout: float | None = None) -> int | None:
        try:
            if timeout is None:
                outcome = await asyncio.shield(self._exited)
            else:
                outcome = await asyncio.wait_for(asyncio.shield(self._exited), timeout)
        finally:
            if self._exit_confirmed:
                self._registry.unregister(self)
        self._returncode = outcome.returncode
        self._reap_source = outcome.reap_source
        return outcome.returncode

    async def communicate(
        self,
        input_data: bytes | None = None,
        *,
        timeout: float | None = None,
        on_stdout: Callable[[bytes], None] | None = None,
        on_stderr: Callable[[bytes], None] | None = None,
    ) -> ProcessOutput:
        async def _communicate() -> ProcessOutput:
            if input_data is not None:
                if self._stdin is None:
                    raise RuntimeError(
                        "ManagedProcess.communicate: input was supplied without "
                        f"a stdin pipe; process_id={self._process_id!r}"
                    )
                self._stdin.write(input_data)
                await self._stdin.drain()
                self._stdin.close()
            stdout_task = asyncio.create_task(self._read_all(self._stdout, on_stdout))
            stderr_task = asyncio.create_task(self._read_all(self._stderr, on_stderr))
            try:
                returncode, stdout, stderr = await asyncio.gather(
                    self.wait(), stdout_task, stderr_task
                )
            finally:
                # A caller that stops waiting leaves no reader behind it.
                for reader_task in (stdout_task, stderr_task):
                    reader_task.cancel()
                await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            return ProcessOutput(stdout=stdout, stderr=stderr, returncode=returncode)

        if timeout is None:
            return await _communicate()
        return await asyncio.wait_for(_communicate(), timeout)

    @staticmethod
    async def _read_all(
        reader: asyncio.StreamReader | None,
        on_chunk: Callable[[bytes], None] | None,
    ) -> bytes:
        if reader is None:
            return b""
        chunks: list[bytes] = []
        while chunk := await reader.read(_READ_CHUNK_BYTES):
            chunks.append(chunk)
            if on_chunk is not None:
                on_chunk(chunk)
        return b"".join(chunks)

    async def read_stderr_snippet(self, max_bytes: int = 4096) -> str:
        if self._stderr is None:
            return ""
        try:
            data = await asyncio.wait_for(self._stderr.read(max_bytes), timeout=1.0)
        except TimeoutError:
            return ""
        return data.decode("utf-8", errors="replace").strip()

    def signal(self, signal_number: int) -> None:
        if not self.is_alive:
            return
        self._registry.signal_nowait(
            self._process_id,
            signal_number,
            process_group=self._new_session,
        )

    def kill(self) -> None:
        self.signal(signal.SIGKILL)

    async def terminate(self, *, grace_s: float = 5.0) -> int | None:
        """Ask this process to exit, escalating to SIGKILL, then report.

        Finalizing (which unregisters this process from its
        :class:`ProcessRegistry`) happens only once the process is confirmed
        no longer alive. A process that survives both signals -- or a caller
        cut off mid-escalation by an enclosing deadline -- stays registered,
        so ``ProcessRegistry.live_identities()`` continues to name it rather
        than silently forgetting a process nobody actually released.
        """
        self._stop_requested = True
        if self.is_alive:
            # TERM, the escalation, and the confirmed reap share this one
            # grace. The tail is the reap: a child that exits on SIGTERM
            # returns before it, and a child that ignores SIGTERM is killed
            # while there is still time to confirm that kill. No second grace
            # is armed.
            deadline = asyncio.get_running_loop().time() + grace_s
            reap_slice = min(grace_s / 4, 0.5)
            self.signal(signal.SIGTERM)
            if not await self._wait_within(
                max(0.0, deadline - asyncio.get_running_loop().time() - reap_slice)
            ):
                self.signal(signal.SIGKILL)
                await self._wait_within(
                    max(0.0, deadline - asyncio.get_running_loop().time())
                )
        returncode = self.returncode
        if not self.is_alive:
            await self.finalize()
        return returncode

    async def hard_kill(self, *, wait_timeout: float = 5.0) -> int | None:
        self._stop_requested = True
        if self.is_alive:
            self.signal(signal.SIGKILL)
            await self._wait_within(wait_timeout)
        returncode = self.returncode
        if self._exit_confirmed:
            await self.finalize()
        return returncode

    async def reap(self, *, wait_timeout: float = 5.0) -> int | None:
        await self._wait_within(wait_timeout)
        returncode = self.returncode
        if self._exit_confirmed:
            await self.finalize()
        return returncode

    async def finalize(self) -> None:
        if self._finalized:
            return
        if not self._exit_confirmed:
            return
        self._finalized = True
        self._registry.unregister(self)
        await asyncio.sleep(0)

    async def _wait_within(self, timeout: float) -> bool:
        try:
            await self.wait(timeout)
        except TimeoutError:
            return False
        except Exception as error:
            logger.debug(f"[managed_process] wait failed: {error}")
        return self._exit_confirmed


async def _terminate_one(process: ManagedProcess, grace_s: float) -> None:
    try:
        await process.terminate(grace_s=grace_s)
    except Exception as error:
        logger.debug(f"[process_registry] terminate failed: {error}")


class ProcessRegistry:
    """The Host lifetime owner of every process the broker starts.

    ``on_refused`` hears, once, the first spawn the broker refused because it
    is lost or closing. It is the registry's own report of a broker that
    cannot start work, made whether or not the broker reported its loss; the
    owner decides whether the refusal is a loss nobody asked for.
    """

    def __init__(
        self,
        broker: ProcessBrokerPort,
        *,
        on_refused: Callable[[ProcessBrokerLost], None] | None = None,
    ) -> None:
        self._broker = broker
        self._live: set[ManagedProcess] = set()
        self._on_refused = on_refused
        self._refusal_reported = False

    def _report_refusal(self, refusal: ProcessBrokerLost) -> None:
        if self._refusal_reported or self._on_refused is None:
            return
        self._refusal_reported = True
        self._on_refused(refusal)

    async def spawn(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        kind: ManagedProcessKind,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        stdin: int | None = None,
        stdout: int | None = None,
        stderr: int | None = None,
        new_session: bool = False,
        pass_fds: tuple[int, ...] = (),
        cwd_descriptor: int | None = None,
    ) -> ManagedProcess:
        try:
            spawned = await self._broker.spawn(
                argv,
                process_kind=kind,
                cwd=cwd,
                env=env,
                stdin=_stream_mode(stdin),
                stdout=_stream_mode(stdout),
                stderr=_stream_mode(stderr, stderr=True),
                new_session=new_session,
                inherited_descriptors=pass_fds,
                cwd_descriptor=cwd_descriptor,
            )
        except ProcessBrokerLost as refusal:
            self._report_refusal(refusal)
            raise
        managed = ManagedProcess(
            spawned,
            kind=kind,
            registry=self,
            new_session=new_session,
        )
        self.register(managed)
        if managed._exit_confirmed:
            self.unregister(managed)
        return managed

    async def spawn_bootstrap(
        self,
        argv: tuple[str, ...] | list[str],
        *,
        view_export: socket.socket,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        pass_fds: tuple[int, ...] = (),
    ) -> ManagedProcess:
        broker = self._broker
        if not isinstance(broker, BootstrapExportBrokerPort):
            raise RuntimeError(
                "The process broker has no private bootstrap export capability"
            )
        try:
            spawned = await broker.spawn_bootstrap(
                argv,
                cwd=cwd,
                env=env,
                inherited_descriptors=pass_fds,
                view_export=view_export,
            )
        except ProcessBrokerLost as refusal:
            self._report_refusal(refusal)
            raise
        managed = ManagedProcess(
            spawned,
            kind=ManagedProcessKind.AGENT_BOOTSTRAP,
            registry=self,
            new_session=True,
        )
        self.register(managed)
        if managed._exit_confirmed:
            self.unregister(managed)
        return managed

    async def run(
        self,
        command: tuple[str, ...],
        *,
        env: dict[str, str] | None = None,
        timeout: float | None,
    ) -> ProcessOutput:
        process = await self.spawn(
            command,
            kind=ManagedProcessKind.SETUP,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            return await process.communicate(timeout=timeout)
        finally:
            # Releasing the child this call started is part of the call, so it
            # runs even when the caller is being cancelled: an unshielded
            # `await` here re-raises at once under an enclosing cancel scope,
            # which would skip the escalation to SIGKILL, the finalization and
            # the unregistration and leave the child running and registered.
            # The shielded sequence is bounded by its own grace, never by the
            # cancelled caller.
            with CancelScope(shield=True):
                await process.terminate(grace_s=1.0)

    def register(self, process: ManagedProcess) -> None:
        self._live.add(process)

    def unregister(self, process: ManagedProcess) -> None:
        self._live.discard(process)

    def signal_nowait(
        self,
        process_id: BrokerProcessId,
        signal_number: int,
        *,
        process_group: bool,
    ) -> None:
        self._broker.signal_nowait(
            process_id,
            signal_number,
            process_group=process_group,
        )

    @property
    def live_count(self) -> int:
        return len(self._live)

    def live_identities(self) -> tuple[int, ...]:
        """PIDs of every process this registry cannot currently confirm exited.

        Reflects live bookkeeping directly rather than a return value, so a
        caller that bounds ``shutdown_all`` with an external deadline can read
        this afterward regardless of whether that call completed or was cut
        short partway through.
        """
        return tuple(sorted(process.pid for process in self._live))

    async def shutdown_all(self, *, grace_s: float = 5.0) -> None:
        """Terminate every live process, in parallel, up to ``grace_s`` each.

        A process that does not confirm exit within that budget stays
        registered rather than being forgotten -- see
        :meth:`ManagedProcess.terminate` -- so ``live_identities()`` names it
        afterward.
        """
        live = tuple(self._live)
        if not live:
            return
        logger.info(f"[process_registry] shutting down {len(live)} live process(es)")
        # Host teardown bounds this call with anyio.move_on_after(..., shield=True).
        # asyncio.gather can leak a foreign CancelledError through that scope.
        async with create_task_group() as tg:
            for process in live:
                tg.start_soon(_terminate_one, process, grace_s)


__all__ = [
    "ManagedProcess",
    "ManagedProcessKind",
    "ProcessOutput",
    "ProcessRegistry",
]
