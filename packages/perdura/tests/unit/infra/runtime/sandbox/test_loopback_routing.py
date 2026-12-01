"""One loopback destination, one answer: the Task's own listener or the Host's.

The choice a gateway makes for a Shell connection and the choice a Host-side
tool makes through the published route are the same routing object, so it is
stated here once over real sockets and a real Unix bridge.
"""

from __future__ import annotations

import contextlib
import socket
import threading

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.network import (
    DEFAULT_NETWORK_STREAM_POLICY,
    NetworkDestinationRequirement,
)
from perdura.infra.runtime.sandbox.network_egress import (
    LoopbackRouting,
    TaskLoopbackEgress,
    task_egress_environment,
)
from perdura.infra.runtime.sandbox.network_egress_transport import (
    UnixEgressClient,
    UnixEgressServer,
)
from perdura.infra.runtime.sandbox.temp_root import allocate_sandbox_socket_path


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _Banner:
    """A real loopback listener that says who it is and counts who came."""

    def __init__(self, banner: bytes) -> None:
        self.connections = 0
        self._banner = banner
        self._listener = socket.socket()
        self._listener.bind(("127.0.0.1", 0))
        self._listener.listen(4)
        self.port = int(self._listener.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _address = self._listener.accept()
            except OSError:
                return
            self.connections += 1
            connection.sendall(self._banner)
            connection.close()

    def close(self) -> None:
        # Closing alone does not wake a blocked accept() on Linux; shutting the
        # listener down does, and where it is refused the close already wakes it.
        with contextlib.suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        self._thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


def _destination(port: int) -> NetworkDestinationRequirement:
    return NetworkDestinationRequirement(host="localhost", port=port)


def _owner() -> TaskLoopbackEgress:
    return TaskLoopbackEgress(environment=task_egress_environment({}))


async def _read_banner(routing: LoopbackRouting, port: int) -> bytes:
    async with routing.open_tcp(_destination(port)) as stream:
        return await stream.receive()


class _Recording(TaskLoopbackEgress):
    """An owner that records which ports it was asked to dial."""

    def __init__(self) -> None:
        super().__init__(environment=task_egress_environment({}))
        self.dialled: list[int | None] = []

    def open_tcp(self, destination: NetworkDestinationRequirement):  # type: ignore[no-untyped-def,override]
        self.dialled.append(destination.port)
        return super().open_tcp(destination)


@pytest.mark.anyio
async def test_the_listening_answer_decides_which_owner_is_dialled() -> None:
    task, host = _Banner(b"task"), _Banner(b"host")
    try:
        listening = {task.port: True, host.port: False}

        async def _listening(destination: NetworkDestinationRequirement) -> bool:
            assert destination.port is not None
            return listening[destination.port]

        in_task, on_host = _Recording(), _Recording()
        routing = LoopbackRouting(task=in_task, host=on_host, listening=_listening)

        assert await _read_banner(routing, task.port) == b"task"
        assert await _read_banner(routing, host.port) == b"host"
        assert in_task.dialled == [task.port]
        assert on_host.dialled == [host.port]
    finally:
        task.close()
        host.close()


@pytest.mark.anyio
async def test_a_bridge_answers_whether_a_task_listener_exists() -> None:
    """The Host asks a namespace over the Unix bridge, without connecting."""

    service = _Banner(b"task")
    asked: list[int | None] = []

    async def _listening(destination: NetworkDestinationRequirement) -> bool:
        asked.append(destination.port)
        return destination.port == service.port

    path = allocate_sandbox_socket_path("perdura-tl")
    server = UnixEgressServer(path=path, authority=_owner(), listening=_listening)
    await server.start()
    try:
        client = UnixEgressClient(
            socket_path=path, policy=DEFAULT_NETWORK_STREAM_POLICY
        )
        assert await client.has_listener(_destination(service.port))
        assert not await client.has_listener(_destination(service.port + 1))
    finally:
        await server.close()
        service.close()

    assert asked == [service.port, service.port + 1]
    assert service.connections == 0


@pytest.mark.anyio
async def test_an_endpoint_without_a_listening_table_refuses_the_question() -> None:
    path = allocate_sandbox_socket_path("perdura-tl")
    server = UnixEgressServer(path=path, authority=_owner())
    await server.start()
    try:
        client = UnixEgressClient(
            socket_path=path, policy=DEFAULT_NETWORK_STREAM_POLICY
        )
        with pytest.raises(OSError, match="listening table"):
            await client.has_listener(_destination(1234))
    finally:
        await server.close()
