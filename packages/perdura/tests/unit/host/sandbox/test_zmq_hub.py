from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import zmq
import zmq.asyncio as zmq_asyncio
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.infra.process.managed_process import (
    ManagedProcess,
    ManagedProcessKind,
    ProcessRegistry,
)
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.sandbox.blob_store import (
    SharedBlobStore,
    decode_uid,
    write_raw_shm,
)
from perdura.infra.runtime.sandbox.task_namespace_entry import ORDINARY_UID
from perdura.infra.runtime.sandbox.zmq_hub import (
    ZMQHub,
    ZMQHubFailed,
    ZMQPeerProtocolError,
)


def _make_hub() -> ZMQHub:
    return ZMQHub(high_water_mark=100)


def _deadline() -> LocalDeadline:
    return LocalDeadline(asyncio.get_running_loop().time() + 1.0)


@asynccontextmanager
async def _running_hub():
    sockets = []
    create = zmq_asyncio.Context.socket

    def record(context, *args, **kwargs):
        socket = create(context, *args, **kwargs)
        sockets.append(socket)
        return socket

    hub = _make_hub()
    with patch.object(zmq_asyncio.Context, "socket", record):
        await hub.ensure_started()
    try:
        yield hub, sockets
    finally:
        await hub.stop()


@asynccontextmanager
async def _peer(hub: ZMQHub, capability):
    socket = zmq_asyncio.Context.instance().socket(zmq.DEALER)
    socket.setsockopt(zmq.IDENTITY, capability.token.encode())
    socket.connect(hub.cmd_addr)
    try:
        yield socket
    finally:
        socket.close(linger=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [zmq.ZMQError(zmq.EAGAIN), RuntimeError("poll")])
async def test_any_poll_failure_terminates_channel_without_retry(
    error: BaseException,
) -> None:
    observed = asyncio.Event()
    poller = MagicMock()

    async def fail():
        observed.set()
        raise error

    poller.poll = AsyncMock(side_effect=fail)
    with patch.object(zmq_asyncio, "Poller", return_value=poller):
        async with _running_hub() as (hub, _):
            await observed.wait()
            with pytest.raises(ZMQHubFailed):
                await hub.ensure_started()
            assert poller.poll.call_count == 1


@pytest.mark.asyncio
async def test_receive_failure_terminates_channel_without_retry() -> None:
    observed = asyncio.Event()
    poller = MagicMock()
    sockets = []

    async def poll():
        return [(sockets[0], zmq.POLLIN)]

    async def receive():
        observed.set()
        raise zmq.ZMQError(zmq.EAGAIN)

    poller.poll = AsyncMock(side_effect=poll)
    with patch.object(zmq_asyncio, "Poller", return_value=poller):
        async with _running_hub() as (hub, sockets):
            with patch.object(sockets[0], "recv_multipart", receive):
                await observed.wait()
                with pytest.raises(ZMQHubFailed):
                    await hub.ensure_started()
            assert poller.poll.call_count == 1


@pytest.mark.asyncio
async def test_send_failure_marks_channel_terminal() -> None:
    async with _running_hub() as (hub, sockets):
        send = AsyncMock(side_effect=zmq.ZMQError(zmq.EAGAIN))
        hub.register("task-1", lambda message: None)
        with patch.object(sockets[0], "send_multipart", send):
            for _ in range(2):
                with pytest.raises(ZMQHubFailed):
                    await hub.send_to("task-1", {"type": "exec"}, deadline=_deadline())
        assert send.call_count == 1


@pytest.mark.asyncio
async def test_send_backpressure_deadline_fails_the_channel_and_all_waiters() -> None:
    async with _running_hub() as (hub, sockets):
        blocked = asyncio.Event()

        async def send(frames):
            await blocked.wait()

        hub.register("task-1", lambda message: None)
        hub.register("task-2", lambda message: None)
        with patch.object(sockets[0], "send_multipart", send):
            with pytest.raises(ZMQHubFailed):
                await hub.send_to(
                    "task-1",
                    {"type": "exec"},
                    deadline=LocalDeadline(asyncio.get_running_loop().time()),
                )
        for task_id in ("task-1", "task-2"):
            with pytest.raises(ZMQHubFailed):
                await hub.await_connected(task_id, 1)
            with pytest.raises(ZMQHubFailed):
                await hub.await_ready(task_id, 1)


@pytest.mark.asyncio
async def test_peer_protocol_violation_closes_only_the_attributable_peer() -> None:
    async with _running_hub() as (hub, _):
        received = []
        bad = hub.register("task-1", received.append)
        good = hub.register("task-2", received.append)
        push = zmq_asyncio.Context.instance().socket(zmq.PUSH)
        push.connect(hub.evt_addr)
        try:
            await push.send_multipart([bad.token.encode(), b"not-json"])
            with pytest.raises(ZMQPeerProtocolError) as captured:
                await hub.await_connected("task-1", 5)
            assert captured.value.task_id == "task-1"
            async with _peer(hub, good) as peer:
                await peer.send_json({"type": "zmq_connected"})
                assert await hub.await_connected("task-2", 5) == {
                    "type": "zmq_connected"
                }
            await hub.ensure_started()
            assert received == []
        finally:
            push.close(linger=0)


@pytest.mark.asyncio
async def test_connected_and_ready_are_distinct_handshake_states() -> None:
    async with _running_hub() as (hub, _):
        capability = hub.register("task-1", lambda message: None)
        async with _peer(hub, capability) as peer:
            await peer.send_json({"type": "zmq_connected"})
            assert await hub.await_connected("task-1", 5) == {"type": "zmq_connected"}
            readiness = asyncio.create_task(hub.await_ready("task-1", 5))
            await asyncio.sleep(0)
            assert not readiness.done()
            await peer.send_json({"type": "sandbox_ready"})
            assert await readiness == {"type": "sandbox_ready"}


@pytest.mark.asyncio
async def test_ready_does_not_complete_connected_handshake() -> None:
    async with _running_hub() as (hub, _):
        capability = hub.register("task-1", lambda message: None)
        async with _peer(hub, capability) as peer:
            await peer.send_json({"type": "sandbox_ready"})
            assert await hub.await_ready("task-1", 5) == {"type": "sandbox_ready"}
            connected = asyncio.create_task(hub.await_connected("task-1", 5))
            try:
                await asyncio.sleep(0)
                assert not connected.done()
            finally:
                connected.cancel()
                await asyncio.gather(connected, return_exceptions=True)


@pytest.mark.asyncio
async def test_ipc_addresses_exist_only_during_owned_lifetime() -> None:
    hub = _make_hub()
    await hub.ensure_started()

    assert hub.cmd_addr.startswith("ipc://")
    assert hub.evt_addr.startswith("ipc://")
    cmd_path = hub.cmd_addr.removeprefix("ipc://")
    evt_path = hub.evt_addr.removeprefix("ipc://")
    assert os.path.exists(cmd_path)
    assert os.path.exists(evt_path)

    await hub.stop()

    assert not os.path.exists(cmd_path)
    assert not os.path.exists(evt_path)


@pytest.mark.asyncio
async def test_independent_hubs_own_distinct_ipc_addresses() -> None:
    hub_a = _make_hub()
    hub_b = _make_hub()
    await hub_a.ensure_started()
    await hub_b.ensure_started()

    assert hub_a.cmd_addr != hub_b.cmd_addr
    assert hub_a.evt_addr != hub_b.evt_addr

    await hub_a.stop()
    await hub_b.stop()


@pytest.mark.asyncio
async def test_cancelled_reader_is_normal_shutdown() -> None:
    async with _running_hub() as (hub, _):
        await hub.stop()
        await hub.stop()


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="requires the root Linux Host credential",
)
async def test_root_host_ipc_accepts_ordinary_peer_and_refuses_an_unrelated_peer() -> (
    None
):
    hub = _make_hub()
    await hub.ensure_started()
    # The peers search the Host's private socket directory for this proof only;
    # it is shared by every later hub, so its own mode returns afterwards.
    parents = {
        parent: parent.stat().st_mode
        for parent in (
            Path(address.removeprefix("ipc://")).parent
            for address in (hub.cmd_addr, hub.evt_addr)
        )
    }
    for parent, mode in parents.items():
        parent.chmod(mode | 0o111)
    blobs = SharedBlobStore()
    blobs.prepare()
    peer = write_raw_shm(b"peer", namespace=blobs.namespace)
    blobs.track(peer)
    name, size, _encoding = decode_uid(peer)
    source = """
import os, socket, sys
from perdura.infra.runtime.sandbox.blob_store import read_shm, write_raw_shm
uid = int(sys.argv[1])
os.setgroups([])
os.setgid(uid)
os.setuid(uid)
for address in sys.argv[2:4]:
    with socket.socket(socket.AF_UNIX) as peer:
        peer.connect(address.removeprefix("ipc://"))
namespace = sys.argv[4].rsplit("_", 1)[0]
transfer = sys.argv[4] + ":" + sys.argv[5] + ":raw"
if read_shm(transfer, namespace=namespace) != b"peer":
    raise RuntimeError("wrong peer transfer")
reply = write_raw_shm(b"child", namespace=namespace)
print(reply, flush=True)
"""
    try:
        async with ProcessBroker.running() as broker:
            registry = ProcessRegistry(broker)
            try:
                for uid, allowed in ((ORDINARY_UID, True), (ORDINARY_UID + 1, False)):
                    child = await ManagedProcess.spawn(
                        (
                            sys.executable,
                            "-c",
                            source,
                            str(uid),
                            hub.cmd_addr,
                            hub.evt_addr,
                            name,
                            str(size),
                        ),
                        kind=ManagedProcessKind.PROBE,
                        registry=registry,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                    )
                    output = await child.communicate(
                        timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
                    )
                    assert (output.returncode == 0) is allowed, output.stderr.decode()
                    if allowed:
                        reply = output.stdout.decode().strip()
                        blobs.track(reply)
                        assert blobs.get(reply) == b"child"
            finally:
                await registry.shutdown_all()
    finally:
        await hub.stop()
        blobs.cleanup()
        for parent, mode in parents.items():
            parent.chmod(mode)
