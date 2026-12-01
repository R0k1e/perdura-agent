from __future__ import annotations

import asyncio
import json

import pytest
import zmq
import zmq.asyncio
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.infra.runtime.sandbox.blob_store import SharedBlobStore
from perdura.infra.runtime.sandbox.zmq_hub import ZMQHub, ZMQPeerUnreachable


@pytest.mark.asyncio
async def test_public_task_id_cannot_address_another_live_task() -> None:
    hub = ZMQHub()
    await hub.ensure_started()
    victim_messages: list[dict[str, object]] = []
    drained = asyncio.Event()
    hub.register("victim-public-id", victim_messages.append)
    attacker_capability = hub.register(
        "attacker-public-id", lambda message: drained.set()
    )
    socket = zmq.asyncio.Context.instance().socket(zmq.PUSH)
    socket.connect(hub.evt_addr)
    try:
        await socket.send_multipart(
            [b"victim-public-id", json.dumps({"type": "forged"}).encode()]
        )
        await socket.send_multipart(
            [
                attacker_capability.token.encode(),
                json.dumps({"type": "barrier"}).encode(),
            ]
        )
        await asyncio.wait_for(drained.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert victim_messages == []
    finally:
        socket.close(linger=0)
        hub.unregister("victim-public-id")
        hub.unregister("attacker-public-id")
        await hub.stop()


@pytest.mark.asyncio
async def test_public_task_id_cannot_receive_another_live_tasks_commands() -> None:
    hub = ZMQHub()
    await hub.ensure_started()
    capability = hub.register("victim-public-id", lambda message: None)
    context = zmq.asyncio.Context.instance()
    victim = context.socket(zmq.DEALER)
    attacker = context.socket(zmq.DEALER)
    victim.setsockopt(zmq.IDENTITY, capability.token.encode())
    attacker.setsockopt(zmq.IDENTITY, b"victim-public-id")
    victim.connect(hub.cmd_addr)
    attacker.connect(hub.cmd_addr)
    try:
        await attacker.send_json({"type": "zmq_connected"})
        await victim.send_json({"type": "zmq_connected"})
        await hub.await_connected("victim-public-id", 5)
        await hub.send_to(
            "victim-public-id",
            {"type": "private-command"},
            deadline=LocalDeadline(asyncio.get_running_loop().time() + 5),
        )
        assert await asyncio.wait_for(
            victim.recv_json(), RUNTIME_OBSERVATION_BUDGET_SECONDS
        ) == {"type": "private-command"}
    finally:
        victim.close(linger=0)
        attacker.close(linger=0)
        hub.unregister("victim-public-id")
        await hub.stop()


@pytest.mark.asyncio
async def test_departed_task_does_not_disable_other_live_tasks() -> None:
    hub = ZMQHub()
    await hub.ensure_started()
    received = asyncio.Event()
    hub.register("departed", lambda message: None)
    hub.unregister("departed")
    capability = hub.register("live", lambda message: received.set())
    socket = zmq.asyncio.Context.instance().socket(zmq.PUSH)
    socket.connect(hub.evt_addr)
    try:
        with pytest.raises(ZMQPeerUnreachable):
            await hub.send_to(
                "departed",
                {"type": "exec"},
                deadline=LocalDeadline(asyncio.get_running_loop().time() + 5),
            )
        await socket.send_multipart(
            [capability.token.encode(), json.dumps({"type": "barrier"}).encode()]
        )
        await asyncio.wait_for(received.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        socket.close(linger=0)
        hub.unregister("live")
        await hub.stop()


@pytest.mark.asyncio
async def test_reregistered_task_refuses_its_previous_capability() -> None:
    hub = ZMQHub()
    await hub.ensure_started()
    received: list[dict[str, object]] = []
    drained = asyncio.Event()
    previous = hub.register("reused-id", received.append)
    current = hub.register("reused-id", received.append)
    barrier = hub.register("barrier", lambda message: drained.set())
    socket = zmq.asyncio.Context.instance().socket(zmq.PUSH)
    socket.connect(hub.evt_addr)
    try:
        for capability, message in (
            (previous, {"type": "stale"}),
            (current, {"type": "current"}),
            (barrier, {"type": "barrier"}),
        ):
            await socket.send_multipart(
                [capability.token.encode(), json.dumps(message).encode()]
            )
        await asyncio.wait_for(drained.wait(), RUNTIME_OBSERVATION_BUDGET_SECONDS)
        assert received == [{"type": "current"}]
    finally:
        socket.close(linger=0)
        hub.unregister("reused-id")
        hub.unregister("barrier")
        await hub.stop()


def test_blob_store_rejects_another_live_task_transfer() -> None:
    victim = SharedBlobStore()
    attacker = SharedBlobStore()
    private_payload = b"victim-private-data"
    uid = victim.put_bytes(private_payload)
    try:
        with pytest.raises(ValueError, match="namespace"):
            attacker.get(uid)
        with pytest.raises(ValueError, match="namespace"):
            attacker.track(uid, runtime_identity="attacker")
        with pytest.raises(ValueError, match="namespace"):
            attacker.delete(uid)
        assert victim.get(uid) == private_payload
    finally:
        victim.cleanup()
        attacker.cleanup()


pytestmark = pytest.mark.contract_family("runtime.sandbox")
