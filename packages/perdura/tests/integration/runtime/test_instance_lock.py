from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from multiprocessing.connection import Connection
from pathlib import Path
from typing import TextIO

import portalocker
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.infra.runtime.instance_lock import (
    InstanceLock,
    InstanceLockFailure,
    InstanceLockHolder,
    InstanceLockState,
    InstanceLockUnavailable,
    instance_lock_path,
    read_instance_lock_holder,
)
from perdura.infra.runtime.running_host import AttachKind, decide_attach

from tools.perdura_development.scripts.validation.local_launch_contract import (
    LaunchEffect,
    local_launch_effect,
)


def test_a_stopped_old_host_does_not_refuse_a_new_starter(tmp_path: Path) -> None:
    instance = tmp_path / "instance"
    holder = InstanceLockHolder(
        pid=os.getpid(),
        started_at=1.0,
        runtime_id="stopped-host",
        listen_origin="http://127.0.0.1:8420",
        product_version="old",
    )
    with InstanceLock(path=instance_lock_path(instance), holder=holder):
        pass

    decision = decide_attach(instance_root=instance, product_version="new")

    assert decision.kind is AttachKind.ABSENT
    with InstanceLock(path=instance_lock_path(instance), holder=holder):
        live_decision = decide_attach(instance_root=instance, product_version="new")
        assert live_decision.kind is AttachKind.MISMATCH


class _HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, format: str, *args: object) -> None:
        del format, args


@local_launch_effect(
    LaunchEffect.DATA_ONLY,
    reason="The native inspection argv comes from the fixed instance-lock observation table and only reads the selected instance and process state.",
)
def test_native_inspection_uses_the_selected_instance_and_preserves_its_owner(
    tmp_path: Path,
) -> None:
    instance = tmp_path / "instance"
    lock_path = instance_lock_path(instance)
    with ThreadingHTTPServer(("127.0.0.1", 0), _HealthHandler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            origin = f"http://127.0.0.1:{server.server_port}"
            holder = InstanceLockHolder(
                pid=os.getpid(),
                started_at=1.0,
                runtime_id="live-host",
                listen_origin=origin,
                product_version="current",
            )
            command = [
                sys.executable,
                "-m",
                "perdura.infra.runtime.running_host",
                "--instance",
                str(instance),
                "--product-version",
                "current",
            ]
            with InstanceLock(path=lock_path, holder=holder):
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                    env=subprocess_environment(),
                )
                decision = json.loads(result.stdout)
                assert decision["kind"] == "attach"
                assert decision["origin"] == origin
                assert read_instance_lock_holder(lock_path) == holder
                with pytest.raises(InstanceLockUnavailable):
                    InstanceLock(path=lock_path, holder=holder).acquire()
            stale = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=True,
                timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS,
                env=subprocess_environment(),
            )
            assert json.loads(stale.stdout)["kind"] == "absent"
            assert read_instance_lock_holder(lock_path) == holder
        finally:
            server.shutdown()
            thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


def _holder(*, pid: int, started_at: float) -> InstanceLockHolder:
    return InstanceLockHolder(
        pid=pid,
        started_at=started_at,
        runtime_id=f"runtime-{pid}",
    )


def test_instance_lock_rejects_second_owner_and_reports_holder(tmp_path: Path) -> None:
    lock_path = tmp_path / "instance.lock"
    first_holder = _holder(pid=101, started_at=1.5)
    second_holder = _holder(pid=202, started_at=2.5)

    with InstanceLock(path=lock_path, holder=first_holder):
        with pytest.raises(InstanceLockUnavailable) as captured:
            with InstanceLock(path=lock_path, holder=second_holder):
                pytest.fail("a second process owner must never enter the lock scope")

        diagnostic = captured.value.diagnostic
        assert diagnostic.location == "InstanceLock.acquire"
        assert diagnostic.reason == "instance_lock_already_held"
        assert diagnostic.path == lock_path
        assert diagnostic.requested_holder == second_holder
        assert diagnostic.current_holder == first_holder


def test_instance_lock_path_is_a_sibling_outside_the_instance_root(
    tmp_path: Path,
) -> None:
    instance_root = tmp_path / "instance-root"

    lock_path = instance_lock_path(instance_root)

    assert lock_path == tmp_path / "instance-root.lock"
    assert lock_path.parent == instance_root.parent
    assert lock_path != instance_root
    assert instance_root not in lock_path.parents


def test_instance_lock_does_not_create_a_missing_parent(tmp_path: Path) -> None:
    missing_parent = tmp_path / "missing"
    lock_path = missing_parent / "instance.lock"

    with pytest.raises(InstanceLockFailure, match="open_lock_file_failed"):
        InstanceLock(
            path=lock_path,
            holder=_holder(pid=101, started_at=1.5),
        ).acquire()

    assert not missing_parent.exists()


def test_instance_lock_release_allows_new_owner(tmp_path: Path) -> None:
    lock_path = tmp_path / "instance.lock"
    first_holder = _holder(pid=101, started_at=1.5)
    second_holder = _holder(pid=202, started_at=2.5)

    with InstanceLock(path=lock_path, holder=first_holder):
        pass

    with InstanceLock(path=lock_path, holder=second_holder):
        stored_holder = InstanceLockHolder.model_validate_json(
            lock_path.read_text(encoding="utf-8")
        )
        assert stored_holder == second_holder


def test_stale_lock_file_content_does_not_claim_ownership(tmp_path: Path) -> None:
    lock_path = tmp_path / "instance.lock"
    stale_holder = _holder(pid=101, started_at=1.5)
    current_holder = _holder(pid=202, started_at=2.5)
    lock_path.write_text(
        json.dumps(stale_holder.model_dump(mode="json")),
        encoding="utf-8",
    )

    with InstanceLock(path=lock_path, holder=current_holder):
        stored_holder = InstanceLockHolder.model_validate_json(
            lock_path.read_text(encoding="utf-8")
        )
        assert stored_holder == current_holder


def test_instance_lock_holder_is_frozen_and_extra_forbidden() -> None:
    holder = _holder(pid=101, started_at=1.5)

    with pytest.raises(ValueError):
        holder.__setattr__("runtime_id", "changed")

    with pytest.raises(ValueError):
        InstanceLockHolder.model_validate(
            {
                "pid": 101,
                "started_at": 1.5,
                "runtime_id": "runtime-101",
                "unexpected": "value",
            }
        )


def test_instance_lock_holder_decodes_a_record_without_listen_fields() -> None:
    holder = InstanceLockHolder.model_validate_json(
        '{"pid": 101, "started_at": 1.5, "runtime_id": "runtime-101"}'
    )

    assert holder.listen_origin is None
    assert holder.product_version is None


def test_instance_lock_holder_records_the_host_origin(tmp_path: Path) -> None:
    lock_path = tmp_path / "instance.lock"
    holder = InstanceLockHolder(
        pid=101,
        started_at=1.5,
        runtime_id="runtime-101",
        listen_origin="http://127.0.0.1:8765",
        product_version="0.1.0",
    )

    with InstanceLock(path=lock_path, holder=holder):
        stored = read_instance_lock_holder(lock_path)

    assert stored == holder


def test_post_lock_write_failure_releases_operating_system_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_path = tmp_path / "write-failure.lock"

    def fail_write(holder: InstanceLockHolder, *args, **kwargs) -> str:
        del holder, args, kwargs
        raise OSError("injected holder write failure")

    with monkeypatch.context() as patch:
        patch.setattr(InstanceLockHolder, "model_dump_json", fail_write)
        with pytest.raises(InstanceLockFailure, match="write_holder"):
            InstanceLock(
                path=lock_path, holder=_holder(pid=101, started_at=1.5)
            ).acquire()

    with InstanceLock(path=lock_path, holder=_holder(pid=202, started_at=2.5)):
        pass


def test_post_lock_fsync_failure_releases_operating_system_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_path = tmp_path / "fsync-failure.lock"

    def fail_fsync(file_descriptor: int) -> None:
        del file_descriptor
        raise OSError("injected fsync failure")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail_fsync)
        with pytest.raises(InstanceLockFailure, match="write_holder"):
            InstanceLock(
                path=lock_path, holder=_holder(pid=101, started_at=1.5)
            ).acquire()

    with InstanceLock(path=lock_path, holder=_holder(pid=202, started_at=2.5)):
        pass


def test_unlock_failure_closes_stream_and_allows_reacquisition(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_path = tmp_path / "unlock-failure.lock"
    lock = InstanceLock(path=lock_path, holder=_holder(pid=101, started_at=1.5))
    lock.acquire()

    def fail_unlock(stream: TextIO) -> None:
        del stream
        raise OSError("injected unlock failure")

    with monkeypatch.context() as patch:
        patch.setattr(
            "perdura.infra.runtime.instance_lock.portalocker.unlock",
            fail_unlock,
        )
        with pytest.raises(InstanceLockFailure, match="release"):
            lock.release()

    with InstanceLock(path=lock_path, holder=_holder(pid=202, started_at=2.5)):
        pass


@contextmanager
def _an_observation_in_progress(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[threading.Event]:
    """Stop another thread inside its observation until the event is set."""

    observing, finish = threading.Event(), threading.Event()
    unlock = portalocker.unlock

    def unlock_when_told(stream: TextIO) -> None:
        if threading.current_thread() is observer:
            observing.set()
            finish.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        unlock(stream)

    observer = threading.Thread(target=InstanceLock.observe, args=(path,))
    monkeypatch.setattr(portalocker, "unlock", unlock_when_told)
    observer.start()
    try:
        assert observing.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        yield finish
    finally:
        finish.set()
        observer.join()


def test_an_owner_that_meets_an_observation_takes_the_lock_after_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "instance.lock"
    with InstanceLock(path=lock_path, holder=_holder(pid=101, started_at=1.5)):
        pass
    lock = portalocker.lock
    refused: list[portalocker.LockFlags] = []
    owner = _holder(pid=202, started_at=2.5)

    with _an_observation_in_progress(lock_path, monkeypatch) as finish:

        def report_refusal(stream: TextIO, flags: portalocker.LockFlags) -> None:
            try:
                lock(stream, flags)
            except portalocker.LockException:
                refused.append(flags)
                finish.set()
                raise

        monkeypatch.setattr(portalocker, "lock", report_refusal)
        with InstanceLock(path=lock_path, holder=owner):
            assert read_instance_lock_holder(lock_path) == owner
            assert InstanceLock.read_live_holder(lock_path) == owner

    assert refused


def test_two_observations_never_take_each_other_for_an_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock_path = tmp_path / "instance.lock"
    with InstanceLock(path=lock_path, holder=_holder(pid=101, started_at=1.5)):
        pass

    with _an_observation_in_progress(lock_path, monkeypatch):
        assert InstanceLock.observe(lock_path).state is InstanceLockState.NOT_HELD


def _hold_lock_in_child(path: str, control: Connection) -> None:
    holder = InstanceLockHolder(
        pid=os.getpid(),
        started_at=1.0,
        runtime_id="child",
    )
    with InstanceLock(path=Path(path), holder=holder):
        control.send("ready")
        control.recv()


def test_subprocess_owner_blocks_then_crash_releases_lock(tmp_path: Path) -> None:
    lock_path = tmp_path / "subprocess.lock"
    process_context = multiprocessing.get_context("spawn")
    parent_control, child_control = process_context.Pipe(duplex=True)
    child = process_context.Process(
        target=_hold_lock_in_child,
        args=(str(lock_path), child_control),
    )
    child.start()
    try:
        assert parent_control.recv() == "ready"
        with pytest.raises(InstanceLockUnavailable):
            InstanceLock(
                path=lock_path,
                holder=_holder(pid=os.getpid(), started_at=2.0),
            ).acquire()
        child.terminate()
        child.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        with InstanceLock(
            path=lock_path,
            holder=_holder(pid=os.getpid(), started_at=3.0),
        ):
            pass
    finally:
        if child.is_alive():
            child.terminate()
            child.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
        parent_control.close()
        child_control.close()


pytestmark = pytest.mark.contract_family("runtime.host")
