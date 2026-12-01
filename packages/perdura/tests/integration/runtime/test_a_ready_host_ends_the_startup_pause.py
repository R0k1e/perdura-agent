"""A Host that holds the process startup pause releases it when it is ready."""

from __future__ import annotations

import gc
from collections.abc import Iterator
from pathlib import Path

import pytest
from helpers.instance_cache import plugin_package_root_store_for_tests
from perdura.bootstrap.http_server import bind_listen_sockets, open_host_server_state
from perdura.infra.config.paths import build_instance_paths
from perdura.primitive.startup_collection import (
    hold_process_startup,
    release_process_startup,
)


@pytest.fixture(autouse=True)
def restore_collection() -> Iterator[None]:
    enabled = gc.isenabled()
    frozen = gc.get_freeze_count()
    yield
    release_process_startup()
    if gc.get_freeze_count() > frozen:
        gc.unfreeze()
    if enabled:
        gc.enable()


@pytest.mark.anyio
async def test_a_ready_host_resumes_collection(
    tmp_path: Path,
    diagnostic_runtime_cache: Path,
) -> None:
    paths = build_instance_paths(repo_root=Path.cwd(), instance_dir=tmp_path)
    (listener,) = bind_listen_sockets(("127.0.0.1",), port=0)
    gc.enable()
    hold_process_startup()
    assert not gc.isenabled()
    try:
        async with open_host_server_state(
            paths=paths,
            shutdown_deadline=10.0,
            dashboard_port=listener.getsockname()[1],
            plugin_package_roots=plugin_package_root_store_for_tests(),
        ):
            assert gc.isenabled()
    finally:
        listener.close()


pytestmark = pytest.mark.contract_family("runtime.host")
