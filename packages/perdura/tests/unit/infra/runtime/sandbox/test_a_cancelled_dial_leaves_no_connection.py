"""A dial that is cancelled closes what it opened, whenever the cancel arrives."""

import gc
import socket
from collections.abc import Iterator

import anyio
import pytest
from anyio.abc import SocketStream
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.network import DEFAULT_NETWORK_STREAM_POLICY
from perdura.infra.runtime.sandbox.loopback_egress import connect_tcp_pinned

pytestmark = pytest.mark.anyio


@pytest.fixture
def uncollected() -> Iterator[None]:
    """Keep the garbage collector from closing what nobody owns."""

    gc.disable()
    try:
        yield
    finally:
        gc.enable()


async def _cancelled_after(turns: int, port: int) -> SocketStream | None:
    """Dial, cancel after so many turns of the loop, and say what was handed over."""

    streams: list[SocketStream] = []

    async def dial() -> None:
        streams.append(
            await connect_tcp_pinned(
                ("127.0.0.1",), port, policy=DEFAULT_NETWORK_STREAM_POLICY
            )
        )

    async with anyio.create_task_group() as group:
        group.start_soon(dial)
        for _ in range(turns):
            await anyio.lowlevel.checkpoint()
        group.cancel_scope.cancel()
    return streams[0] if streams else None


@pytest.mark.usefixtures("uncollected")
async def test_a_dial_cancelled_at_any_turn_leaves_no_connection() -> None:
    cancelled = 0
    while True:
        with socket.create_server(("127.0.0.1", 0)) as server:
            stream = await _cancelled_after(cancelled, server.getsockname()[1])
            if stream is not None:
                await stream.aclose()
                break
            # The dial has ended, so a connection it made is already waiting.
            server.setblocking(False)
            try:
                accepted, _ = server.accept()
            except BlockingIOError:
                cancelled += 1
                continue
            with accepted:
                accepted.settimeout(RUNTIME_OBSERVATION_BUDGET_SECONDS)
                assert await anyio.to_thread.run_sync(accepted.recv, 1) == b"", (
                    f"left open after {cancelled} turns"
                )
        cancelled += 1
    assert cancelled > 1
