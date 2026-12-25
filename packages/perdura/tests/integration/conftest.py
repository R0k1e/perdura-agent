"""Shared provisioning for low-level integration tests."""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import anyio
import pytest
import pytest_asyncio
from anyio.from_thread import start_blocking_portal
from helpers.http_sdk_lane_app import (
    LaneHost,
    WorkerHostLane,
    scripted_lane_host_opener,
)
from helpers.queued_inference import QueuedInferenceServer
from helpers.tool_sandbox_lane_support import discard_observations
from perdura.infra.runtime.execution.task_environment import (
    require_shared_task_environment,
)
from scratch_tree_deletion import BackgroundTreeDeleter


@pytest.fixture(scope="session", autouse=True)
def _dashboard_release_input(request: pytest.FixtureRequest) -> None:
    """Every integration test runs the real product, which needs the real bundle.

    Declared for the tree rather than for the tests found to need it today: the
    ones that do are 35 files, they reach the requirement through the production
    host rather than by naming it, and the set grows with every new test that
    executes a Step. Enumerating it is what goes stale. A pure workflow-boundary
    module may opt out when it does not launch the product at all.
    """
    integration_root = Path(__file__).parent
    integration_items = tuple(
        item
        for item in request.session.items
        if item.path.is_relative_to(integration_root)
    )
    if integration_items and all(
        item.get_closest_marker("no_dashboard_release_input") is not None
        for item in integration_items
    ):
        return
    request.getfixturevalue("dashboard_release_input")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def worker_host_lane(
    tmp_path_factory: pytest.TempPathFactory,
) -> AsyncIterator[WorkerHostLane]:
    """Own one reusable Host lane for the current xdist worker process.

    pytest-asyncio turns the session loop only while a session-loop test or
    fixture runs, so the Host gets a loop thread of its own that keeps turning
    whichever loop pytest is driving. The lane's one scripted inference server
    outlives every Host the lane opens.
    """
    worker_root = Path(tmp_path_factory.mktemp("worker-host-lane"))
    with (
        QueuedInferenceServer(()) as inference,
        start_blocking_portal(backend="asyncio") as host_loop,
    ):
        lane = WorkerHostLane(
            worker_root,
            portal=host_loop,
            opener=scripted_lane_host_opener(inference),
            inference=inference,
        )
        async with lane:
            yield lane


@pytest.fixture(scope="module")
def module_temp_root(
    tmp_path_factory: pytest.TempPathFactory,
    scratch_tree_deleter: BackgroundTreeDeleter,
) -> Iterator[Path]:
    """Own one disposable scratch root for a module's shared observations."""
    name = scratch_tree_deleter.unused_name("module-temp")
    root = Path(tmp_path_factory.mktemp(name, numbered=False))
    try:
        yield root
    finally:
        discard_observations(root)
        if not scratch_tree_deleter.discard(root):
            raise RuntimeError(
                "packages/perdura/tests/integration/conftest.py:module_temp_root: "
                "module scratch cleanup did not remove its root; "
                f"root={root!s} expected=absent"
            )


@pytest_asyncio.fixture(name="host", loop_scope="session")
async def worker_host(worker_host_lane: WorkerHostLane) -> AsyncIterator[LaneHost]:
    """Give one test a healthy worker Host and settle its new Jobs afterward."""
    host = await worker_host_lane.begin_test()
    try:
        yield host
    finally:
        await worker_host_lane.finish_test()


@pytest.fixture
def lane_inference(
    host: LaneHost, worker_host_lane: WorkerHostLane
) -> QueuedInferenceServer:
    """The scripted server the worker Host reaches; a test loads its turns."""
    del host
    return worker_host_lane.inference


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[object]):
    outcome = yield
    report = outcome.get_result()
    if report.when != "call" or not report.failed:
        return
    lane = item.funcargs.get("worker_host_lane")
    if isinstance(lane, WorkerHostLane):
        lane.mark_tainted(f"test failed: nodeid={item.nodeid!r} phase={call.when!r}")
        refused = lane.inference.refused_turn_notes()
        if refused:
            report.sections.append(("refused inference turns", "\n".join(refused)))


@pytest.fixture(scope="session")
def diagnostic_runtime_cache_root(
    tmp_path_factory: pytest.TempPathFactory,
    shared_task_environment_cache_root: Path,
) -> Path:
    """Copy only the proven current seed; diagnostics still measure real files."""
    entry = anyio.run(
        require_shared_task_environment, shared_task_environment_cache_root
    )
    root = tmp_path_factory.mktemp("diagnostic-runtime-cache")
    shutil.copytree(entry.parent, root / entry.parent.name, symlinks=True)
    anyio.run(require_shared_task_environment, root)
    return root


@pytest.fixture
def diagnostic_runtime_cache(
    monkeypatch: pytest.MonkeyPatch,
    diagnostic_runtime_cache_root: Path,
) -> Path:
    """Keep the Host's storage observation independent of historical build caches."""
    monkeypatch.setenv(
        "PERDURA_TASK_ENVIRONMENT_CACHE_DIR", str(diagnostic_runtime_cache_root)
    )
    return diagnostic_runtime_cache_root
