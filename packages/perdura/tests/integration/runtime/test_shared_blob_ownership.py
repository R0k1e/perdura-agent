"""Shared-memory release remains owned across interrupted transfers."""

from __future__ import annotations

import errno
import signal
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import SupportsIndex

import anyio
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.runtime.sandbox import blob_store
from perdura.infra.runtime.sandbox.blob_store import (
    BlobPurpose,
    SharedBlobStore,
    create_shared_blob_journal,
    decode_uid,
    reclaim_shared_blob_journals,
)

pytestmark = pytest.mark.contract_family("runtime.sandbox")


def test_failed_unlink_keeps_owned_bytes_until_cleanup_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SharedBlobStore()
    uid = store.put_bytes(b"owned")
    store.track(uid, runtime_identity="runtime-release")
    segment_name, _, _ = decode_uid(uid)
    original_open = blob_store.open_shared_memory

    def unavailable_once(*, name: str) -> None:
        raise BlockingIOError(errno.EAGAIN, "injected transient unlink failure")

    try:
        with monkeypatch.context() as injected:
            injected.setattr(blob_store, "unlink_shared_memory", unavailable_once)
            store.delete_by_purpose("runtime-release", BlobPurpose.SANDBOX_PAYLOAD)
        retained = original_open(name=segment_name, namespace=store.namespace)
        retained.close()
        store.cleanup()
        with pytest.raises(FileNotFoundError):
            original_open(name=segment_name, namespace=store.namespace)
    finally:
        try:
            leaked = original_open(name=segment_name, namespace=store.namespace)
        except FileNotFoundError:
            pass
        else:
            leaked.unlink()
            leaked.close()


_CRASHING_TRANSFER = """
import os
import sys
from pathlib import Path
from perdura.infra.runtime.sandbox import blob_store, exec_output
from perdura.infra.runtime.sandbox.process_state import SandboxProcessContext
from perdura.primitive.identities import ContextId

root = Path(sys.argv[1])
phase = sys.argv[2]
directory = blob_store.create_shared_blob_journal(root)

def gate(name):
    print(name, flush=True)
    sys.stdin.buffer.read(1)
    raise RuntimeError("allocation gate was unexpectedly released")

if phase == "allocation-size":
    original = blob_store.create_shared_memory
    current_name = None
    def allocate_with_name(*, name=None, size, namespace):
        global current_name
        current_name = name
        return original(name=name, size=size, namespace=namespace)
    def resize_and_wait(fd, size):
        gate(current_name)
    blob_store.create_shared_memory = allocate_with_name
    os.ftruncate = resize_and_wait
    blob_store.SharedBlobStore(journal_directory=directory).put_bytes(b"resizing")
elif phase == "allocation-copy":
    original = blob_store.create_shared_memory
    def allocate_and_wait(*, size, namespace, name=None):
        segment = original(size=size, namespace=namespace, name=name)
        gate(segment.name)
        return segment
    blob_store.create_shared_memory = allocate_and_wait
    blob_store.SharedBlobStore(journal_directory=directory).put_bytes(b"copying")
elif phase == "sandbox-notification":
    blob_store.SharedBlobStore(journal_directory=directory).prepare()
    def notify_and_wait(ctx, message):
        gate(blob_store.decode_uid(message["uid"])[0])
    exec_output.write_msg = notify_and_wait
    context = SandboxProcessContext(
        patch={"shared_blob_journal_directory": str(directory)},
        blob_namespace=directory.name,
        workdir=str(root),
        context_id=ContextId("crashing-transfer"),
        run_id=None,
        runtime_identity="crashing-transfer",
    )
    exec_output.shm_put_python_value_impl(context, {"value": 42}, purpose="finish_payload")
else:
    store = blob_store.SharedBlobStore(journal_directory=directory)
    uid = store.put_bytes(b"host-owned")
    gate(blob_store.decode_uid(uid)[0])
"""


@pytest.mark.parametrize(
    "phase",
    ["allocation-size", "allocation-copy", "sandbox-notification", "host-death"],
)
async def test_killed_transfer_owner_is_reclaimed_without_allocation_notification(
    tmp_path: Path, phase: str
) -> None:
    root = tmp_path / "owners"
    other_root = tmp_path / "another-instance"
    live = SharedBlobStore(journal_directory=create_shared_blob_journal(other_root))
    live_uid = live.put_bytes(b"another live owner")
    process = await anyio.open_process(
        [sys.executable, "-u", "-c", _CRASHING_TRANSFER, str(root), phase],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=subprocess_environment(),
    )
    name: str | None = None
    try:
        if process.stdout is None:
            raise RuntimeError("transfer owner has no readiness pipe")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            readiness = await process.stdout.receive(256)
        name = readiness.decode().strip()
        if phase != "allocation-size":
            allocated = blob_store.open_shared_memory(
                name=name, namespace=name.rsplit("_", 1)[0]
            )
            allocated.close()
        process.kill()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            assert await process.wait() == -signal.SIGKILL
        assert reclaim_shared_blob_journals(root) == ()
        with pytest.raises(FileNotFoundError):
            blob_store.open_shared_memory(name=name, namespace=name.rsplit("_", 1)[0])
        assert live.get(live_uid) == b"another live owner"
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await process.aclose()
        live.cleanup()
        if name is not None:
            try:
                blob_store.unlink_shared_memory(name=name)
            except FileNotFoundError:
                pass


def test_startup_reclaim_retains_failed_unlink_for_next_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "owners"
    store = SharedBlobStore(journal_directory=create_shared_blob_journal(root))
    uid = store.put_bytes(b"retained")
    name, _, _ = decode_uid(uid)

    def unavailable(*, name: str) -> None:
        raise PermissionError(errno.EACCES, "injected unlink admission failure")

    try:
        with monkeypatch.context() as injected:
            injected.setattr(blob_store, "unlink_shared_memory", unavailable)
            assert store.cleanup() == (name,)
            assert reclaim_shared_blob_journals(root) == (name,)
        assert reclaim_shared_blob_journals(root) == ()
        with pytest.raises(FileNotFoundError):
            blob_store.open_shared_memory(name=name, namespace=name.rsplit("_", 1)[0])
    finally:
        reclaim_shared_blob_journals(root)


class _GatedSerialization:
    def __init__(self, entered: threading.Event, release: threading.Event) -> None:
        self._entered = entered
        self._release = release

    def __reduce_ex__(self, protocol: SupportsIndex, /) -> tuple[object, tuple[bytes]]:
        self._entered.set()
        if not self._release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("serialization was never released")
        return bytes, (b"serialized",)


def test_terminal_retirement_retains_an_active_producer_and_stops_late_allocations(
    tmp_path: Path,
) -> None:
    directory = create_shared_blob_journal(tmp_path / "owners")
    store = SharedBlobStore(journal_directory=directory)
    entered = threading.Event()
    release = threading.Event()
    with ThreadPoolExecutor(max_workers=1) as workers:
        producing = workers.submit(
            store.put_python_value, _GatedSerialization(entered, release)
        )
        try:
            assert entered.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            assert store.retire() is False
            assert directory.is_dir()
        finally:
            release.set()
        with pytest.raises(RuntimeError, match="retired"):
            producing.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    assert store.retire() is True
    assert directory.exists() is False
    with pytest.raises(RuntimeError, match="retired"):
        store.put_bytes(b"late allocation")


def test_ordinary_cleanup_keeps_the_store_reusable_before_terminal_retirement(
    tmp_path: Path,
) -> None:
    directory = create_shared_blob_journal(tmp_path / "owners")
    store = SharedBlobStore(journal_directory=directory)
    store.put_bytes(b"first")
    assert store.cleanup() == ()
    later = store.put_bytes(b"later")
    assert store.get(later) == b"later"
    assert store.retire() is True
    assert store.retire() is True
    assert directory.exists() is False


def test_interrupted_copy_keeps_allocation_owned_before_uid_publication(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SharedBlobStore()
    allocated_names: list[str] = []

    original_create = blob_store.create_shared_memory

    class InterruptedCopyMemory:
        def __init__(
            self, *, size: int, namespace: str, name: str | None = None
        ) -> None:
            self._segment = original_create(size=size, namespace=namespace, name=name)
            self.name = self._segment.name

        @property
        def buf(self) -> memoryview:
            allocated_names.append(self.name)
            raise RuntimeError("injected interruption before shared-memory copy")

        def close(self) -> None:
            self._segment.close()

    try:
        with monkeypatch.context() as injected:
            injected.setattr(blob_store, "create_shared_memory", InterruptedCopyMemory)
            with pytest.raises(RuntimeError, match="injected interruption"):
                store.put_bytes(b"unpublished")
        store.cleanup()
        assert len(allocated_names) == 1
        with pytest.raises(FileNotFoundError):
            blob_store.open_shared_memory(
                name=allocated_names[0], namespace=store.namespace
            )
    finally:
        for name in allocated_names:
            try:
                leaked = blob_store.open_shared_memory(
                    name=name, namespace=store.namespace
                )
            except FileNotFoundError:
                continue
            leaked.unlink()
            leaked.close()
