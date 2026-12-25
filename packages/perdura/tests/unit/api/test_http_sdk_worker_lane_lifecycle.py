"""Behavior contract for the xdist-worker-owned HTTP Host lane."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from anyio.from_thread import BlockingPortal, start_blocking_portal
from fastapi import FastAPI
from helpers import http_sdk_lane_app
from helpers.held_contexts import HeldContext
from helpers.http_sdk_lane_app import (
    BASE_URL,
    LaneHost,
    LaneHostOpener,
    WorkerHostLane,
    headers,
    open_shared_served_lane_host,
)
from helpers.queued_inference import QueuedInferenceServer
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import SERVED_APP_CLIENT_TIMEOUT_SECONDS
from perdura.abi.context import ContextLifecycle
from perdura.abi.tool.availability import AgentRole
from perdura.contracts.dashboard.contexts import DashboardContextDirectoryView
from perdura.contracts.messaging.cursor import encode_message_log_cursor
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.kernel.context.models import ContextRecord
from perdura.primitive.identities import ContextId, LogPosition
from perdura.sdk import Client


@pytest.fixture
def host_loop() -> Iterator[BlockingPortal]:
    """The lane's own loop thread, as `worker_host_lane` gives it one."""
    with start_blocking_portal(backend="asyncio") as portal:
        yield portal


class _IdleRuntime:
    """The Application of a fake Host that serves HTTP only.

    It has no Personal Context, and each Context it archived owns no work.
    """

    state = SimpleNamespace(contexts=SimpleNamespace(personal_context_id=None))

    async def read(self, context_id: ContextId, question):
        idle = ContextRecord(
            context_id=context_id,
            parent_context_id=None,
            layer=AgentRole.WORKSPACE,
            instructions="",
        )
        return HeldContext(idle).ask(question)


@pytest.fixture(autouse=True)
def http_only_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        http_sdk_lane_app,
        "application_services",
        lambda host: SimpleNamespace(runtime=_IdleRuntime()),
    )


@pytest.fixture
def host_opener() -> tuple[
    list[Path],
    LaneHostOpener,
]:
    roots: list[Path] = []

    @asynccontextmanager
    async def open_host(root: Path) -> AsyncIterator[LaneHost]:
        InstanceApiToken(root).ensure()
        roots.append(root)

        def response(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200, json={"observed_at": 0, "items": []}, request=request
            )

        transport = httpx.MockTransport(response)
        async with httpx.AsyncClient(
            base_url=BASE_URL,
            transport=transport,
        ) as raw:
            async with Client.connect(BASE_URL, transport=transport) as sdk:
                yield LaneHost(
                    app=FastAPI(),
                    http=raw,
                    sdk=sdk,
                    store_root=root,
                    base_url=BASE_URL,
                )

    return roots, open_host


@pytest.mark.asyncio
async def test_successful_tests_reuse_one_healthy_host_and_root(
    tmp_path: Path,
    host_loop: BlockingPortal,
    host_opener: tuple[list[Path], LaneHostOpener],
) -> None:
    roots, opener = host_opener
    lane = WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=opener,
        inference=QueuedInferenceServer(()),
    )

    async with lane:
        first = await lane.begin_test()
        await lane.finish_test()
        second = await lane.begin_test()

        assert second.store_root == first.store_root
        assert len(roots) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason",
    ("test failure", "settlement failure", "health failure", "Host task exit"),
)
async def test_tainted_host_is_retired_before_the_next_test(
    tmp_path: Path,
    host_loop: BlockingPortal,
    host_opener: tuple[list[Path], LaneHostOpener],
    reason: str,
) -> None:
    roots, opener = host_opener
    lane = WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=opener,
        inference=QueuedInferenceServer(()),
    )

    async with lane:
        first = await lane.begin_test()
        lane.mark_tainted(reason)
        await lane.finish_test()
        second = await lane.begin_test()

        assert second.store_root != first.store_root
        assert len(roots) == 2


@pytest.mark.asyncio
async def test_worker_lane_closes_its_current_host_once_at_worker_end(
    tmp_path: Path,
    host_loop: BlockingPortal,
    host_opener: tuple[list[Path], LaneHostOpener],
) -> None:
    roots, opener = host_opener
    lane = WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=opener,
        inference=QueuedInferenceServer(()),
    )

    async with lane:
        await lane.begin_test()
        await lane.finish_test()

    assert len(roots) == 1


class _ToggleableDelayTransport(httpx.AsyncBaseTransport):
    """A transport double whose response can be made to stall on demand.

    `httpx.AsyncClient`'s default timeout does not fire over `ASGITransport`
    (the client hands the request straight to the app coroutine, bypassing
    the connect/read phases the default timeout wraps), and this double
    reproduces that same in-process shape so a test can make one request
    stall past a configured cleanup budget without a real clock-bound sleep.
    """

    def __init__(self) -> None:
        self.delay_seconds = 0.0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.delay_seconds:
            await anyio.sleep(self.delay_seconds)
        return httpx.Response(
            200, json={"observed_at": 0, "items": []}, request=request
        )


@pytest.mark.asyncio
async def test_a_stalled_cleanup_call_times_out_instead_of_hanging_the_worker(
    tmp_path: Path,
    host_loop: BlockingPortal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled per-test cleanup call must not block the rest of the queue.

    Regression for the xdist worker hangs traced to `finish_test`'s Context
    settlement call having no effective timeout: every remaining test on the
    same worker queued behind one stalled cleanup until the gate's own abort
    ceiling caught it minutes later.
    """
    monkeypatch.setattr(
        "helpers.http_sdk_lane_app._WORKER_LANE_CLEANUP_TIMEOUT_SECONDS",
        0.05,
    )
    roots: list[Path] = []
    transports: list[_ToggleableDelayTransport] = []

    @asynccontextmanager
    async def opener(root: Path) -> AsyncIterator[LaneHost]:
        InstanceApiToken(root).ensure()
        roots.append(root)
        transport = _ToggleableDelayTransport()
        transports.append(transport)
        async with httpx.AsyncClient(base_url=BASE_URL, transport=transport) as raw:
            async with Client.connect(BASE_URL, transport=transport) as sdk:
                yield LaneHost(
                    app=FastAPI(),
                    http=raw,
                    sdk=sdk,
                    store_root=root,
                    base_url=BASE_URL,
                )

    lane = WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=opener,
        inference=QueuedInferenceServer(()),
    )

    async with lane:
        first = await lane.begin_test()
        transports[-1].delay_seconds = 5.0

        with (
            anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            pytest.raises(TimeoutError),
        ):
            await lane.finish_test()

        second = await lane.begin_test()
        assert second.store_root != first.store_root
        assert len(roots) == 2


@pytest.mark.asyncio
async def test_a_stalled_setup_listing_times_out_instead_of_hanging_the_worker(
    tmp_path: Path,
    host_loop: BlockingPortal,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled per-test setup listing must not block the rest of the queue.

    Regression for the same class of bug as the cleanup-side test above, but
    for `begin_test`'s own baseline Context listing: it made the identical
    unbounded `ASGITransport` call and had no timeout or recovery of its own
    until this fix, so a stall there hung the worker exactly as a stalled
    `finish_test` did.
    """
    monkeypatch.setattr(
        "helpers.http_sdk_lane_app._WORKER_LANE_CLEANUP_TIMEOUT_SECONDS",
        0.05,
    )
    roots: list[Path] = []
    transports: list[_ToggleableDelayTransport] = []

    @asynccontextmanager
    async def opener(root: Path) -> AsyncIterator[LaneHost]:
        InstanceApiToken(root).ensure()
        roots.append(root)
        transport = _ToggleableDelayTransport()
        transports.append(transport)
        async with httpx.AsyncClient(base_url=BASE_URL, transport=transport) as raw:
            async with Client.connect(BASE_URL, transport=transport) as sdk:
                yield LaneHost(
                    app=FastAPI(),
                    http=raw,
                    sdk=sdk,
                    store_root=root,
                    base_url=BASE_URL,
                )

    lane = WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=opener,
        inference=QueuedInferenceServer(()),
    )

    async with lane:
        first = await lane.begin_test()
        await lane.finish_test()
        transports[-1].delay_seconds = 5.0

        with (
            anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS),
            pytest.raises(TimeoutError),
        ):
            await lane.begin_test()

        second = await lane.begin_test()
        assert second.store_root != first.store_root
        assert len(roots) == 2


@pytest.mark.asyncio
async def test_the_worker_host_answers_while_its_callers_loop_is_blocked(
    tmp_path: Path,
    host_loop: BlockingPortal,
) -> None:
    """The shared Host does not run on the loop of the test using it.

    Blocking this test's loop stands in for pytest running any other loop --
    an anyio test's, a synchronous test's -- on the same worker. A Host that
    needed the caller's loop could not answer; one on its own loop does.
    """
    lane = WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=open_shared_served_lane_host,
        inference=QueuedInferenceServer(()),
    )

    async with lane:
        host = await lane.begin_test()
        with httpx.Client(
            base_url=host.base_url, timeout=SERVED_APP_CLIENT_TIMEOUT_SECONDS
        ) as blocking:
            response = blocking.get("/health", headers=headers("lane-blocked-caller"))
        await lane.finish_test()

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_a_finished_test_leaves_its_contexts_closed(
    tmp_path: Path,
    host_loop: BlockingPortal,
) -> None:
    """Settlement ends a test owner and releases its runtime before the next."""

    lane = WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=open_shared_served_lane_host,
        inference=QueuedInferenceServer(()),
    )

    async with lane:
        first = await lane.begin_test()
        started = await first.http.post(
            "/api/v1/contexts",
            json={
                "instructions": "Return a short acknowledgement",
                "spec": {"model_id": "gpt-4o-mini", "mcp_servers": []},
            },
            headers=headers("lane-settlement-create", "lane-settlement-create"),
        )
        assert started.status_code == 200, started.text
        context_id = started.json()["context_id"]
        await lane.finish_test()
        second = await lane.begin_test()
        listed = await second.http.get(
            "/ui-api/v1/workspaces", headers=headers("lane-settlement-list")
        )
        await lane.finish_test()

    assert second.store_root == first.store_root
    assert listed.status_code == 200
    phases = {
        str(summary.context_id): summary.lifecycle
        for summary in DashboardContextDirectoryView.model_validate_json(
            listed.content
        ).items
    }
    assert phases[context_id] is ContextLifecycle.CLOSED


@pytest.mark.asyncio
async def test_cleanup_waits_for_children_before_parent_and_preserves_personal_root(
    tmp_path: Path, host_loop: BlockingPortal
) -> None:
    contexts: list[dict[str, object]] = []
    closed: list[str] = []

    def response(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ui-api/v1/workspaces":
            return httpx.Response(200, json={"observed_at": 0, "items": contexts})
        if request.method == "POST" and request.url.path.endswith(":archive"):
            context_id = request.url.path.removeprefix(
                "/api/v1/workspaces/"
            ).removesuffix(":archive")
            assert request.url.params["wait_for_archived"] == "true"
            assert request.headers["Idempotency-Key"]
            closed.append(context_id)
            return httpx.Response(
                200,
                json={
                    "workspace_id": context_id,
                    "revision": 2,
                    "lifecycle": "closed",
                    "cursor": encode_message_log_cursor(
                        LogPosition(2), context_id=ContextId(context_id)
                    ),
                },
            )
        return httpx.Response(200, json={})

    @asynccontextmanager
    async def opener(root: Path) -> AsyncIterator[LaneHost]:
        InstanceApiToken(root).ensure()
        transport = httpx.MockTransport(response)
        async with httpx.AsyncClient(base_url=BASE_URL, transport=transport) as raw:
            async with Client.connect(BASE_URL, transport=transport) as sdk:
                yield LaneHost(app=FastAPI(), http=raw, sdk=sdk, store_root=root)

    async with WorkerHostLane(
        tmp_path / "worker",
        portal=host_loop,
        opener=opener,
        inference=QueuedInferenceServer(()),
    ) as lane:
        await lane.begin_test()
        for context_id, parent, layer in (
            ("personal", None, "personal"),
            ("parent", "personal", "workspace"),
            ("child", "parent", "child"),
        ):
            contexts.append(
                {
                    "context_id": context_id,
                    "parent_context_id": parent,
                    "layer": layer,
                    "title": context_id,
                    "instructions": "",
                    "lifecycle": "open",
                    "revision": 0,
                    "availability": "available",
                    "cursor": encode_message_log_cursor(
                        LogPosition(0), context_id=ContextId(context_id)
                    ),
                }
            )
        await lane.finish_test()
    assert closed == ["child", "parent"]
