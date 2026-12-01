"""ZMQHub — host-side ZMQ multiplexer for sandbox subprocesses.

Owns two permanent sockets (lifetime = host process):
  ROUTER (bind, cmd_port): routes commands to subprocess DEALERs; receives CONNECTED
  PULL   (bind, evt_port): fan-in of all subprocess PUSH event sockets

Each sandbox subprocess uses:
  DEALER (identity=live capability, connect to cmd_port): receives commands; sends CONNECTED
  PUSH   (sync, connect to evt_port): sends events (exec_result, syscall_request, ...)

Because the hub owns exactly two sockets regardless of how many subprocesses are
running, concurrent subprocess teardown no longer races with socket lifecycle.
"""

from __future__ import annotations

import asyncio
import errno
import json
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import (
    Any,  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
)

import anyio
import icontract
import zmq
import zmq.asyncio as zmq_asyncio
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.execution.sandbox import SandboxPeerCapability
from perdura.infra.runtime.sandbox.task_namespace_launch import (
    prepare_ordinary_peer_ipc,
)
from perdura.infra.runtime.sandbox.temp_root import (
    allocate_sandbox_socket_path,
)
from perdura.infra.runtime.sandbox.zmq_heartbeat import (
    LIVENESS_PROBE_MESSAGE_TYPE,
    heartbeat_for,
)
from perdura.infra.runtime.shutdown_debt import OwnedSocketIdentity


class ZMQHubFailed(RuntimeError):
    """The owned ZMQ channel failed and cannot be reused or restarted."""


class ZMQPeerProtocolError(RuntimeError):
    def __init__(self, task_id: str, reason: str) -> None:
        self.task_id = task_id
        super().__init__(
            "ZMQHub protocol violation; "
            f"location=decode_ipc_message task_id={task_id!r} reason={reason}"
        )


class ZMQPeerUnreachable(RuntimeError):
    """libzmq no longer holds a connection for this peer's routing identity.

    Attributable to one task, like a protocol violation and unlike a socket
    failure, so it never fails the channel every other sandbox shares.
    """

    def __init__(self, task_id: str, reason: str) -> None:
        self.task_id = task_id
        super().__init__(
            "ZMQHub peer unreachable; "
            f"location=probe_peer_addressable task_id={task_id!r} reason={reason}"
        )


class ZMQHub:
    """Host-side ZMQ multiplexer for sandbox subprocess IPC.

    Transport boundary — TCP to IPC migration (Unix domain sockets):
    ZMQ IPC (``ipc://``) uses Unix domain sockets instead of TCP loopback.
    Benefits over TCP:
      1. No port allocation or ephemeral-port exhaustion.
      2. CLONE_NEWNET isolation (sandbox network namespace) does NOT affect Unix
         sockets — they go through the VFS layer, not the network stack.  This
         means Landlock's /tmp allow-rule keeps the channel open after network
         isolation is applied, and the previous post-connect CLONE_NEWNET trick
         (needed to preserve an already-established TCP socket) is no longer
         required for correctness.
      3. Slightly lower latency (no TCP/IP header processing).
    Socket files are created in /tmp and deleted in stop().
    """

    def __init__(
        self, high_water_mark: int = 1000, silence_timeout: float = 30.0
    ) -> None:
        self._hwm = high_water_mark
        self._heartbeat = heartbeat_for(silence_timeout)
        self._router: zmq_asyncio.Socket | None = None
        self._pull: zmq_asyncio.Socket | None = None
        self.cmd_addr: str = ""
        self.evt_addr: str = ""
        self._reader_task: asyncio.Task[None] | None = None
        self._handlers: dict[
            str, Callable[[dict[str, Any]], None]
        ] = {}  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        self._connection_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._ready_futures: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._capabilities: dict[str, SandboxPeerCapability] = {}
        self._peer_tasks: dict[bytes, str] = {}
        self._started = False
        self._failure: ZMQHubFailed | None = None
        self._socket_identities: tuple[OwnedSocketIdentity, ...] = ()

    async def ensure_started(self) -> None:
        """Lazily bind sockets and start the reader task (idempotent).

        A failed channel is terminal. Recovery requires a new ZMQHub lifecycle.
        """
        if self._failure is not None:
            raise self._failure
        if self._started:
            if self._reader_task is not None and self._reader_task.done():
                failure = self._failure
                if failure is None:
                    failure = ZMQHubFailed(
                        "ZMQHub.ensure_started: reader exited without channel failure context"
                    )
                raise failure
            return
        zmq_ctx = zmq_asyncio.Context.instance()

        # Addresses are resolved at the source: a sandboxed peer connects with
        # exactly this string, and resolving a symlinked prefix from inside a
        # confined profile is itself denied.
        self._router = zmq_ctx.socket(zmq.ROUTER)
        self._router.setsockopt(zmq.SNDHWM, self._hwm)
        self._router.setsockopt(zmq.RCVHWM, self._hwm)
        self._router.setsockopt(zmq.HEARTBEAT_IVL, self._heartbeat.interval_ms)
        self._router.setsockopt(zmq.HEARTBEAT_TIMEOUT, self._heartbeat.timeout_ms)
        # Without this a command addressed to a peer libzmq has already dropped
        # is discarded in silence, and the caller learns nothing until its own
        # deadline expires -- at which point elapsed time is all it has to
        # reason from. With it, the send names the task it could not reach.
        self._router.setsockopt(zmq.ROUTER_MANDATORY, 1)
        self.cmd_addr = f"ipc://{allocate_sandbox_socket_path('perdura-cmd')}"
        self._router.bind(self.cmd_addr)

        self._pull = zmq_ctx.socket(zmq.PULL)
        self._pull.setsockopt(zmq.RCVHWM, self._hwm)
        self.evt_addr = f"ipc://{allocate_sandbox_socket_path('perdura-evt')}"
        self._pull.bind(self.evt_addr)
        for address in (self.cmd_addr, self.evt_addr):
            prepare_ordinary_peer_ipc(Path(address.removeprefix("ipc://")))
        self._socket_identities = tuple(
            OwnedSocketIdentity.capture(Path(address.removeprefix("ipc://")))
            for address in (self.cmd_addr, self.evt_addr)
        )

        loop = asyncio.get_running_loop()
        self._reader_task = loop.create_task(self._reader(), name="zmq-hub-reader")
        self._started = True
        logger.debug(
            f"[zmq_hub] started cmd_addr={self.cmd_addr} evt_addr={self.evt_addr}"
        )

    async def stop(self) -> None:
        """Cancel reader task, close sockets, and remove IPC socket files."""
        if self._reader_task is not None:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
            self._reader_task = None
        if self._router is not None:
            self._router.close(linger=0)
            self._router = None
        if self._pull is not None:
            self._pull.close(linger=0)
            self._pull = None
        # Remove IPC socket files; silently ignore if already gone.
        for identity in self._socket_identities:
            identity.reclaim()
        self._socket_identities = ()
        self._started = False

    def unreleased_sockets(self) -> tuple[OwnedSocketIdentity, ...]:
        return self._socket_identities

    def _fail(self, error: BaseException, *, location: str) -> ZMQHubFailed:
        failure = self._failure
        if failure is None:
            failure = ZMQHubFailed(
                f"{location}: ZMQ channel failed; cause={type(error).__name__}: {error}"
            )
            self._failure = failure
            for future in self._connection_futures.values():
                if not future.done():
                    future.set_exception(failure)
            for future in self._ready_futures.values():
                if not future.done():
                    future.set_exception(failure)
            if self._router is not None:
                self._router.close(linger=0)
                self._router = None
            if self._pull is not None:
                self._pull.close(linger=0)
                self._pull = None
        return failure

    def _fail_peer(self, error: ZMQPeerProtocolError) -> None:
        future = self._connection_futures.get(error.task_id)
        ready_future = self._ready_futures.get(error.task_id)
        self._handlers.pop(error.task_id, None)
        capability = self._capabilities.pop(error.task_id, None)
        if capability is not None:
            self._peer_tasks.pop(capability.token.encode(), None)
        if future is not None and not future.done():
            future.set_exception(error)
        if ready_future is not None and not ready_future.done():
            ready_future.set_exception(error)
        logger.error(str(error))

    def register(
        self, task_id: str, handler: Callable[[dict[str, Any]], None]
    ) -> SandboxPeerCapability:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        """Mint one private transport identity for this live registration."""
        self.unregister(task_id)
        capability = SandboxPeerCapability(token=secrets.token_urlsafe(32))
        self._capabilities[task_id] = capability
        self._peer_tasks[capability.token.encode()] = task_id
        loop = asyncio.get_running_loop()
        self._connection_futures[task_id] = loop.create_future()
        self._ready_futures[task_id] = loop.create_future()
        self._handlers[task_id] = handler
        return capability

    def unregister(self, task_id: str) -> None:
        """Remove the handler and cancel any pending connection_future."""
        self._handlers.pop(task_id, None)
        capability = self._capabilities.pop(task_id, None)
        if capability is not None:
            self._peer_tasks.pop(capability.token.encode(), None)
        fut = self._connection_futures.pop(task_id, None)
        if fut is not None and not fut.done():
            fut.cancel()
        ready_fut = self._ready_futures.pop(task_id, None)
        if ready_fut is not None and not ready_fut.done():
            ready_fut.cancel()

    def _mark_ready(
        self,
        task_id: str,
        msg: dict[str, Any],
        *,
        source: str,
    ) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        fut = self._ready_futures.get(task_id)
        if fut is not None and not fut.done():
            fut.set_result(msg)
            logger.debug(f"[zmq_hub] READY from task_id={task_id} source={source}")
            return
        if fut is None:
            logger.warning(
                "[zmq_hub] READY for unregistered task_id="
                f"{task_id!r} source={source}; registered={sorted(self._ready_futures)}"
            )
            return
        logger.debug(
            f"[zmq_hub] duplicate READY from task_id={task_id} source={source}"
        )

    @icontract.require(
        lambda self, task_id: task_id in self._connection_futures,
        "task_id must be registered before calling await_connected",
    )
    async def await_connected(self, task_id: str, timeout: float) -> dict[str, Any]:
        """Wait for the subprocess transport to become command-routable."""
        fut = self._connection_futures[task_id]
        shielded = asyncio.shield(fut)
        if timeout > 0:
            with anyio.fail_after(timeout):
                return await shielded
        return await shielded

    @icontract.require(
        lambda self, task_id: task_id in self._ready_futures,
        "task_id must be registered before calling await_ready",
    )
    async def await_ready(self, task_id: str, timeout: float) -> dict[str, Any]:
        """Wait for the child runtime to finish bootstrap initialization."""
        fut = self._ready_futures[task_id]
        shielded = asyncio.shield(fut)
        if timeout > 0:
            with anyio.fail_after(timeout):
                return await shielded
        return await shielded

    async def send_to(
        self,
        task_id: str,
        msg: dict[str, Any],
        *,
        deadline: LocalDeadline,
    ) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        """Send a command to the subprocess identified by task_id."""
        if self._failure is not None:
            raise self._failure
        router = self._router
        if router is None:
            raise RuntimeError(
                "ZMQHub.send_to: router is not initialized and no terminal "
                f"failure exists; task_id={task_id!r}"
            )
        routing_identity = self._routing_identity(task_id)
        payload = json.dumps(msg, ensure_ascii=False).encode()
        try:
            with anyio.fail_after(deadline.remaining_seconds(anyio.current_time())):
                await router.send_multipart([routing_identity, payload])
        except TimeoutError as error:
            raise self._fail(error, location="ZMQHub.send_to.deadline") from error
        except zmq.ZMQError as error:
            if error.errno != errno.EHOSTUNREACH:
                raise self._fail(error, location="ZMQHub.send_to") from error
            raise ZMQPeerUnreachable(
                task_id,
                f"the ROUTER holds no connection for this routing identity; "
                f"message_type={msg.get('type')!r}",
            ) from error
        except BaseException as error:
            if isinstance(error, asyncio.CancelledError):
                raise
            raise self._fail(error, location="ZMQHub.send_to") from error

    def _send_nowait_error(
        self, frames: list[bytes], *, location: str
    ) -> BaseException | None:
        """Send without blocking and return what it failed with, if anything.

        ``zmq.asyncio.Socket.send_multipart`` with ``NOBLOCK`` performs the send
        inline and reports the outcome on an already-finished Future instead of
        raising, so a caller guarding only with ``try`` sees nothing and leaves
        the Future's exception unretrieved.
        """
        router = self._router
        if router is None:
            raise ZMQHubFailed(f"{location}: the ROUTER socket is closed")
        sent = router.send_multipart(frames, flags=zmq.NOBLOCK)
        if not isinstance(sent, asyncio.Future):
            raise ZMQHubFailed(
                f"{location}: a non-blocking send returned "
                f"{type(sent).__name__}, not a Future, so its outcome cannot be read"
            )
        if not sent.done():
            sent.cancel()
            raise ZMQHubFailed(f"{location}: a non-blocking send did not settle inline")
        return sent.exception()

    def probe_peer_addressable(self, task_id: str) -> None:
        """Raise ``ZMQPeerUnreachable`` unless libzmq can still reach the peer.

        The probe is a send, because libzmq exposes peer presence only by
        refusing to route. A full queue answers the question affirmatively --
        a peer with a backlog is a peer that is connected.
        """
        if self._failure is not None:
            raise self._failure
        if self._router is None:
            raise ZMQPeerUnreachable(
                task_id, "the ROUTER socket is closed, so no peer is addressable"
            )
        payload = json.dumps(
            {"type": LIVENESS_PROBE_MESSAGE_TYPE}, ensure_ascii=False
        ).encode()
        location = f"ZMQHub.probe_peer_addressable task_id={task_id!r}"
        error = self._send_nowait_error(
            [self._routing_identity(task_id), payload], location=location
        )
        if error is None or isinstance(error, zmq.Again):
            return
        if not isinstance(error, zmq.ZMQError) or error.errno != errno.EHOSTUNREACH:
            raise self._fail(error, location=location) from error
        raise ZMQPeerUnreachable(
            task_id,
            "the ROUTER holds no connection for this routing identity, so "
            "libzmq's heartbeat has already dropped the peer",
        ) from error

    def _mark_connected(
        self,
        task_id: str,
        msg: dict[str, Any],
        *,
        source: str,
    ) -> None:  # Type-boundary rationale: ZMQ IPC message; schema defined by sandbox subprocess protocol
        fut = self._connection_futures.get(task_id)
        if fut is not None and not fut.done():
            fut.set_result(msg)
            logger.debug(f"[zmq_hub] CONNECTED from task_id={task_id} source={source}")
            return
        if fut is None:
            logger.warning(
                "[zmq_hub] CONNECTED for unregistered task_id="
                f"{task_id!r} source={source}; registered={sorted(self._connection_futures)}"
            )
            return
        logger.debug(
            f"[zmq_hub] duplicate CONNECTED from task_id={task_id} source={source}"
        )

    def _routing_identity(self, task_id: str) -> bytes:
        capability = self._capabilities.get(task_id)
        if capability is None:
            raise ZMQPeerUnreachable(task_id, "no live peer registration")
        return capability.token.encode()

    def _decode_ipc_message(
        self, frames: list[bytes]
    ) -> tuple[str, dict[str, Any]] | None:
        if not frames:
            return None
        task_id = self._peer_tasks.get(frames[0])
        if task_id is None:
            return None
        if len(frames) != 2:
            raise ZMQPeerProtocolError(task_id, "expected exactly two IPC frames")
        try:
            msg = json.loads(frames[1])
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ZMQPeerProtocolError(
                task_id,
                f"invalid JSON payload error={type(error).__name__}: {error}",
            ) from error
        if not isinstance(msg, dict):
            raise ZMQPeerProtocolError(
                task_id,
                f"expected object payload actual={type(msg).__name__}",
            )
        return task_id, msg

    async def _handle_router_msg(self) -> None:
        if self._router is None:
            return
        frames = await self._router.recv_multipart()
        try:
            decoded = self._decode_ipc_message(frames)
        except ZMQPeerProtocolError as error:
            self._fail_peer(error)
            return
        if decoded is None:
            return
        task_id, msg = decoded
        if msg.get("type") == "zmq_connected":
            self._mark_connected(task_id, msg, source="router")
        elif msg.get("type") == "sandbox_ready":
            self._mark_ready(task_id, msg, source="router")
        else:
            logger.debug(
                f"[zmq_hub] ROUTER unexpected type={msg.get('type')!r} task_id={task_id}"
            )

    async def _handle_pull_msg(self) -> None:
        if self._pull is None:
            return
        frames = await self._pull.recv_multipart()
        try:
            decoded = self._decode_ipc_message(frames)
        except ZMQPeerProtocolError as error:
            self._fail_peer(error)
            return
        if decoded is None:
            return
        task_id, msg = decoded
        if msg.get("type") == "zmq_connected":
            logger.debug(
                f"[zmq_hub] ignoring PULL connected for task_id={task_id}; "
                "ROUTER handshake is the single connected authority"
            )
            return
        if msg.get("type") == "sandbox_ready":
            logger.debug(
                f"[zmq_hub] ignoring PULL ready for task_id={task_id}; "
                "ROUTER handshake is the single ready authority"
            )
            return
        handler = self._handlers.get(task_id)
        if handler is not None:
            handler(msg)

    @icontract.require(
        lambda self: self._router is not None and self._pull is not None,
        "ZMQHub sockets not initialized — call start() before _reader()",
    )
    async def _reader(self) -> None:
        """Dispatch until cancellation or the first terminal channel failure."""
        if self._router is None or self._pull is None:
            raise RuntimeError(
                "[ZMQHub._reader] sockets not initialized; @require contract violated"
            )
        router = self._router
        pull = self._pull
        poller = zmq_asyncio.Poller()
        poller.register(router, zmq.POLLIN)
        poller.register(pull, zmq.POLLIN)
        while True:
            try:
                events = dict(await poller.poll())
            except asyncio.CancelledError:
                break
            except BaseException as error:
                failure = self._fail(error, location="ZMQHub._reader.poll")
                logger.error(str(failure))
                break

            try:
                if router in events:
                    await self._handle_router_msg()
                if pull in events:
                    await self._handle_pull_msg()
            except asyncio.CancelledError:
                break
            except BaseException as error:
                failure = self._fail(error, location="ZMQHub._reader.receive")
                logger.error(str(failure))
                break


__all__ = [
    "ZMQHub",
    "ZMQHubFailed",
    "ZMQPeerProtocolError",
    "ZMQPeerUnreachable",
]
