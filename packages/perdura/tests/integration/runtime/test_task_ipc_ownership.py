"""One sandbox's private channel and blob namespace belong to it alone."""

from __future__ import annotations

import asyncio
import os
import sys

import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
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
from perdura.infra.runtime.sandbox.task_namespace_launch import ORDINARY_UID


@pytest.mark.asyncio
@pytest.mark.skipif(
    sys.platform != "linux" or os.geteuid() != 0,
    reason="requires the root Linux Host credential",
)
async def test_root_host_blobs_accept_the_ordinary_peer_and_refuse_an_unrelated_one() -> (
    None
):
    blobs = SharedBlobStore()
    blobs.prepare()
    peer = write_raw_shm(b"peer", namespace=blobs.namespace)
    blobs.track(peer)
    name, size, _encoding = decode_uid(peer)
    source = """
import os, sys
from perdura.infra.runtime.sandbox.blob_store import read_shm, write_raw_shm
uid = int(sys.argv[1])
os.setgroups([])
os.setgid(uid)
os.setuid(uid)
namespace = sys.argv[2].rsplit("_", 1)[0]
transfer = sys.argv[2] + ":" + sys.argv[3] + ":raw"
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
                        (sys.executable, "-c", source, str(uid), name, str(size)),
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
        blobs.cleanup()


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
