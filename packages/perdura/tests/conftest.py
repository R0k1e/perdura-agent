"""Conftest for the perdura test tree.

One cross-tree decision lives here: `tests/` on `sys.path`, so unit tests can
import the top-level `fakes` module. The Dashboard release input moved to the
repository-root conftest, which is the only conftest both controlled test roots
read — two tests under `apps/perdura-cli/tests` seed a real Task environment and so
need the same bundle.
"""

from __future__ import annotations

import sys
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import pytest_asyncio
from helpers.package_cache import LocalDistributionWheels
from helpers.permissions_preview import request_host_default_permissions
from perdura.infra.process.managed_process import ProcessRegistry
from perdura.infra.process.process_broker import ProcessBroker
from perdura.infra.runtime.execution.task_environment_cache import (
    SharedTaskEnvironmentCache,
)
from tzlocal import reload_localzone

_tests_dir = Path(__file__).parent
if str(_tests_dir) not in sys.path:
    sys.path.insert(0, str(_tests_dir))


# The zone of the machine the recordings were made on; the Host reads it at start.
_RECORDED_ZONE = "Asia/Singapore"


@pytest.fixture
def recorded_zone(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """This process runs in the recorded zone, whatever the machine is set to."""

    with monkeypatch.context() as scoped:
        scoped.setenv("TZ", _RECORDED_ZONE)
        time.tzset()
        # The zone's name is read once per process and kept.
        reload_localzone()
        yield
    time.tzset()
    reload_localzone()


@pytest.fixture(scope="session")
def task_environment_cache(
    shared_task_environment_cache_root: Path,
) -> SharedTaskEnvironmentCache:
    """The run-wide cache a test uses when it wants a real Task environment.

    A test that is *about* the cache builds its own under `tmp_path`, because it
    counts builds or corrupts an entry on purpose. Everything else wants one
    real environment for the whole run rather than its own 884 MB copy.
    """

    return SharedTaskEnvironmentCache(shared_task_environment_cache_root)


@pytest.fixture(scope="session")
def local_distribution_wheels(
    tmp_path_factory: pytest.TempPathFactory,
) -> LocalDistributionWheels:
    """Local wheels a Task installs a scaffolding library from, without an index."""

    return LocalDistributionWheels(tmp_path_factory.mktemp("local-wheels"))


@pytest_asyncio.fixture(loop_scope="session")
async def process_registry() -> AsyncIterator[ProcessRegistry]:
    """One broker per test, on the session loop the Host lane already uses."""
    async with ProcessBroker.running() as broker:
        registry = ProcessRegistry(broker)
        try:
            yield registry
        finally:
            await registry.shutdown_all()


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Tests that request process_registry run on the same session loop it uses."""
    session_loop = pytest.mark.asyncio(loop_scope="session")
    for item in items:
        fixturenames = getattr(item, "fixturenames", ())
        if "process_registry" in fixturenames:
            item.add_marker(session_loop, append=False)


@pytest.fixture(autouse=True)
def _harness_host_permissions(request: pytest.FixtureRequest) -> Iterator[None]:
    """Run each test's harness Hosts under the preview unless it asks the default."""
    request_host_default_permissions(
        request.node.get_closest_marker("host_default_permissions") is not None
    )
    try:
        yield
    finally:
        request_host_default_permissions(False)
