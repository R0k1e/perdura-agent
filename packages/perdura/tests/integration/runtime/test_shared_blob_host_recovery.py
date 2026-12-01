"""A killed Host's shared-memory ownership is reconciled before services open."""

from __future__ import annotations

import errno
import signal
import subprocess
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

import anyio
import pytest
from helpers.config_service import build_test_bootstrap_config
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import host_subprocess_environment
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.persistence.instance.store_layout import (
    instance_shared_blob_owners_root,
)
from perdura.infra.runtime.sandbox import blob_store
from perdura.infra.runtime.sandbox.blob_store import (
    SharedBlobStore,
    create_shared_blob_journal,
    decode_uid,
)
from perdura.infra.transport.remote_access.backend_state import (
    build_local_only_backend_server_state,
)

pytestmark = pytest.mark.contract_family("runtime.host")

_HOST_WITH_ALLOCATION = """
import sys
from pathlib import Path
import anyio
from perdura.app.config.final_bootstrap import FinalBootstrapConfig, FinalRuntimeBootstrapConfig
from perdura.bootstrap.application_host import DefaultApplicationServicesFactory
from perdura.infra.persistence.instance.store_layout import instance_shared_blob_owners_root
from perdura.infra.runtime.sandbox.blob_store import SharedBlobStore, create_shared_blob_journal, decode_uid
from perdura.infra.transport.remote_access.backend_state import build_local_only_backend_server_state
from perdura.kernel.config import StepExecutionConfig

async def main():
    root = Path(sys.argv[1])
    async with DefaultApplicationServicesFactory().open(
        config=FinalBootstrapConfig(runtime=FinalRuntimeBootstrapConfig(
            step_execution=StepExecutionConfig(runtime_operation_timeout_seconds=float(sys.argv[2]))
        )),
        store_root=root,
        shutdown_deadline=1.0,
        backend_server_state=build_local_only_backend_server_state(),
    ):
        directory = create_shared_blob_journal(instance_shared_blob_owners_root(root))
        store = SharedBlobStore(journal_directory=directory)
        uid = store.put_bytes(b"Host-owned transfer")
        print(decode_uid(uid)[0], flush=True)
        await anyio.Event().wait()

anyio.run(main)
"""


async def test_host_sigkill_retains_unreleased_names_and_reclaims_before_reopen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    stderr_path = tmp_path / "host-stderr.log"
    with stderr_path.open("wb") as stderr:
        process = await anyio.open_process(
            [
                sys.executable,
                "-u",
                "-c",
                _HOST_WITH_ALLOCATION,
                str(root),
                str(
                    build_test_bootstrap_config().runtime.step_execution.runtime_operation_timeout_seconds
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=stderr,
            env=host_subprocess_environment(),
        )
    name: str | None = None
    try:
        if process.stdout is None:
            raise RuntimeError("Host has no readiness pipe")
        try:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                readiness = await process.stdout.receive(256)
        except anyio.EndOfStream:
            pytest.fail(stderr_path.read_text())
        name = readiness.decode().strip()
        segment = blob_store.open_shared_memory(
            name=name, namespace=name.rsplit("_", 1)[0]
        )
        segment.close()
        process.kill()
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            assert await process.wait() == -signal.SIGKILL

        def unavailable(*, name: str) -> None:
            raise PermissionError(errno.EACCES, "injected failed Host reclaim")

        factory = DefaultApplicationServicesFactory()
        with monkeypatch.context() as injected:
            injected.setattr(blob_store, "unlink_shared_memory", unavailable)
            with pytest.raises(
                RuntimeError, match="Shared-memory ownership reclaim failed"
            ):
                async with factory.open(
                    config=build_test_bootstrap_config(),
                    store_root=root,
                    shutdown_deadline=1.0,
                    backend_server_state=build_local_only_backend_server_state(),
                ):
                    pytest.fail(
                        "Host exposed services with unresolved shared-memory ownership"
                    )

        retained = blob_store.open_shared_memory(
            name=name, namespace=name.rsplit("_", 1)[0]
        )
        retained.close()
        async with factory.open(
            config=build_test_bootstrap_config(),
            store_root=root,
            shutdown_deadline=1.0,
            backend_server_state=build_local_only_backend_server_state(),
        ) as reopened:
            assert reopened.runtime is not None
            with pytest.raises(FileNotFoundError):
                blob_store.open_shared_memory(
                    name=name, namespace=name.rsplit("_", 1)[0]
                )
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        await process.aclose()
        if name is not None:
            try:
                leaked = blob_store.open_shared_memory(
                    name=name, namespace=name.rsplit("_", 1)[0]
                )
            except FileNotFoundError:
                pass
            else:
                leaked.unlink()
                leaked.close()


async def test_new_host_refuses_a_prior_hosts_active_native_allocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "instance"
    entered = threading.Event()
    release = threading.Event()
    original_create = blob_store.create_shared_memory
    allocated_names: list[str] = []
    producing: Future[str] | None = None

    def blocked_create(*, size: int, namespace: str, name: str | None = None):
        if name is None:
            raise RuntimeError("a tracked allocation must already have a name")
        allocated_names.append(name)
        entered.set()
        if not release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError("allocation was never released")
        return original_create(size=size, namespace=namespace, name=name)

    factory = DefaultApplicationServicesFactory()
    with ThreadPoolExecutor(max_workers=1) as workers:
        try:
            async with factory.open(
                config=build_test_bootstrap_config(),
                store_root=root,
                shutdown_deadline=0.05,
                backend_server_state=build_local_only_backend_server_state(),
            ):
                directory = create_shared_blob_journal(
                    instance_shared_blob_owners_root(root)
                )
                store = SharedBlobStore(journal_directory=directory)
                monkeypatch.setattr(blob_store, "create_shared_memory", blocked_create)
                producing = workers.submit(store.put, b"prior Host producer")
                assert await anyio.to_thread.run_sync(
                    entered.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
            with pytest.raises(RuntimeError, match=r"active.*producer"):
                async with factory.open(
                    config=build_test_bootstrap_config(),
                    store_root=root,
                    shutdown_deadline=1.0,
                    backend_server_state=build_local_only_backend_server_state(),
                ):
                    pytest.fail(
                        "Host served while an older producer still held its domain"
                    )
            assert directory.is_dir()
            release.set()
            uid = producing.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            async with factory.open(
                config=build_test_bootstrap_config(),
                store_root=root,
                shutdown_deadline=1.0,
                backend_server_state=build_local_only_backend_server_state(),
            ):
                name, _, _ = decode_uid(uid)
                with pytest.raises(FileNotFoundError):
                    blob_store.open_shared_memory(
                        name=name, namespace=name.rsplit("_", 1)[0]
                    )
        finally:
            release.set()
            try:
                if producing is not None:
                    producing.result(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
            finally:
                for name in allocated_names:
                    try:
                        blob_store.unlink_shared_memory(name=name)
                    except FileNotFoundError:
                        pass
