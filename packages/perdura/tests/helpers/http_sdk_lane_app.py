"""Lane-private composition of the real Perdura HTTP host for behavior tests.

Every helper here starts the production ``create_app`` composition root with a
throwaway instance directory, so tests observe real Application behavior through
raw Public/Dashboard/Ingress HTTP and through the generated Remote SDK client.
"""

from __future__ import annotations

import asyncio
import socket
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
)
from contextlib import (
    AbstractAsyncContextManager,
    AsyncExitStack,
    asynccontextmanager,
)
from dataclasses import dataclass
from pathlib import Path
from typing import Concatenate, Protocol

import anyio
import httpx
from anyio.from_thread import BlockingPortal
from fastapi import FastAPI
from loguru import logger
from perdura.abi.context import ContextLifecycle
from perdura.abi.execution.run_phase import RunPhase
from perdura.api.http.deps import SERVER_STATE_KEY, HostServerState
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
)
from perdura.app.application_services import ApplicationServices
from perdura.bootstrap.application_host import ShutdownClock
from perdura.contracts.dashboard.contexts import (
    DashboardContextDirectoryItemView,
    DashboardContextDirectoryView,
)
from perdura.contracts.public.workspace_lifecycle import PublicWorkspaceLifecycleView
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.execution.task_environment_cache import remove_tree
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.kernel.run.models import MUTATING_RUN_PHASES
from perdura.primitive.identities import ContextId, RequestId
from perdura.sdk import Client

from helpers.http_app import (
    create_test_http_app,
    known_test_client,
    test_operator_http,
)
from helpers.permissions_preview import run_permissions_preview
from helpers.queued_inference import (
    SCRIPTED_MODEL_ID,
    QueuedInferenceServer,
    ScriptedModel,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client

BASE_URL = "http://perdura.test"

# The models every worker lane Host reaches its one scripted server through,
# written once before that Host starts. A test chooses a variant by
# `ContextCreateSpec.model_id`; none of them is changed by a test.
LANE_UNSTREAMED_MODEL_ID = "fake-model-unstreamed"
LANE_RESPONSES_MODEL_ID = "fake-responses-model"
LANE_MODELS: tuple[ScriptedModel, ...] = (
    ScriptedModel(model_id=SCRIPTED_MODEL_ID),
    ScriptedModel(model_id=LANE_UNSTREAMED_MODEL_ID, stream=False),
    ScriptedModel(
        model_id=LANE_RESPONSES_MODEL_ID,
        protocol="responses",
        model_name="gpt-5.4",
    ),
)

# `WorkerHostLane` reuses one Host across every test on its xdist worker, so an
# unbounded call in either `begin_test`'s setup listing or `finish_test`'s
# settlement would block every remaining test on that worker instead of
# surfacing as this one test's failure. Each bounds its whole sequence with
# `anyio.fail_after`, which cancels from outside the calls regardless of what
# a transport enforces; settlement closes each test-owned Context through the formal operator
# boundary and waits for actual resource release, so the bound covers that wait.
_WORKER_LANE_CLEANUP_TIMEOUT_SECONDS = RUNTIME_OBSERVATION_BUDGET_SECONDS

type LaneHostOpener = Callable[[Path], AbstractAsyncContextManager["LaneHost"]]


class HostLoop(Protocol):
    """Where a Host's own objects must be awaited."""

    async def run[T](self, call: Callable[[], Awaitable[T]]) -> T: ...


@dataclass(frozen=True)
class CallerLoop:
    """A Host opened inside the test that uses it runs on that test's loop."""

    async def run[T](self, call: Callable[[], Awaitable[T]]) -> T:
        return await call()


@dataclass(frozen=True)
class PortalHostLoop:
    """A Host running on its own loop thread, reached from any other loop."""

    portal: BlockingPortal

    async def run[T](self, call: Callable[[], Awaitable[T]]) -> T:
        return await asyncio.wrap_future(self.portal.start_task_soon(call))


class HostLoopStream[T]:
    """An Application stream produced on the Host loop, read from a test's loop.

    Every step and the close run on the loop that owns the stream's
    subscriptions, so a test can iterate it exactly as it would a local one.
    """

    def __init__(self, loop: HostLoop, stream: AsyncIterator[T]) -> None:
        self._loop = loop
        self._next: Callable[[], Awaitable[T]] = stream.__anext__
        if not isinstance(stream, AsyncGenerator):
            raise TypeError(
                "helpers.http_sdk_lane_app.HostLoopStream: the Host stream must "
                "be closable; "
                f"actual_type={type(stream).__name__!r}"
            )
        self._close: Callable[[], Awaitable[None]] = stream.aclose

    def __aiter__(self) -> HostLoopStream[T]:
        return self

    async def __anext__(self) -> T:
        return await self._loop.run(self._next)

    async def aclose(self) -> None:
        await self._loop.run(self._close)


@dataclass
class LaneHostLiveness:
    """Mutable observation shared by a running lane and its owner."""

    alive: bool = False
    failure: BaseException | None = None


@dataclass(frozen=True)
class LaneHost:
    """One running host exposed through raw HTTP, the SDK, and its schemas.

    `http` and `sdk` belong to the loop of the test holding this value.
    `loop` runs an in-process call against `app`'s Application on the loop the
    Host itself runs on.
    """

    app: FastAPI
    http: httpx.AsyncClient
    sdk: Client
    store_root: Path
    base_url: str = BASE_URL
    liveness: LaneHostLiveness | None = None
    loop: HostLoop = CallerLoop()

    async def read[**P, T](
        self,
        read: Callable[Concatenate[Path, P], Awaitable[T]],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Run a store-rooted read of this Host on the loop the Host runs on."""
        return await self.loop.run(lambda: read(self.store_root, *args, **kwargs))

    async def on_loop[**P, T](
        self,
        call: Callable[P, Awaitable[T]],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> T:
        """Await an in-process call on this Host's Application on its own loop."""
        return await self.loop.run(lambda: call(*args, **kwargs))


@asynccontextmanager
async def open_lane_host(
    store_root: Path,
    *,
    shutdown_clock: ShutdownClock | None = None,
    shutdown_deadline: float | None = None,
) -> AsyncIterator[LaneHost]:
    app = create_test_http_app(
        store_root,
        shutdown_clock=shutdown_clock,
        shutdown_deadline=shutdown_deadline,
    )
    liveness = LaneHostLiveness()
    try:
        async with app.router.lifespan_context(app):
            liveness.alive = True
            transport = httpx.ASGITransport(app=app)
            token = InstanceApiToken(store_root).read()
            async with (
                httpx.AsyncClient(
                    base_url=BASE_URL,
                    transport=transport,
                    headers={"Authorization": f"Bearer {token}"},
                ) as raw,
                Client.connect(BASE_URL, transport=transport, token=token) as sdk,
            ):
                known = known_test_client(sdk, store_root)
                marker = test_operator_http.set(raw)
                try:
                    with known:
                        yield LaneHost(
                            app=app,
                            http=raw,
                            sdk=sdk,
                            store_root=store_root,
                            liveness=liveness,
                        )
                finally:
                    test_operator_http.reset(marker)
    except BaseException as error:
        liveness.failure = error
        raise
    finally:
        liveness.alive = False


@asynccontextmanager
async def open_served_lane_host(
    store_root: Path, *, listener: socket.socket | None = None
) -> AsyncIterator[LaneHost]:
    """Open one worker-reusable Host with a real loopback HTTP authority.

    With `listener` the Host itself also knows the address it is served on.
    """
    app = create_test_http_app(
        store_root,
        dashboard_port=None if listener is None else listener.getsockname()[1],
    )
    liveness = LaneHostLiveness()
    try:
        async with app.router.lifespan_context(app):
            async with serve_http_app(app, listener=listener) as base_url:
                liveness.alive = True
                token = InstanceApiToken(store_root).read()
                async with served_app_client(base_url, token=token) as raw:
                    async with Client.connect(base_url, token=token) as sdk:
                        marker = test_operator_http.set(raw)
                        try:
                            with known_test_client(sdk, store_root):
                                yield LaneHost(
                                    app=app,
                                    http=raw,
                                    sdk=sdk,
                                    store_root=store_root,
                                    base_url=base_url,
                                    liveness=liveness,
                                )
                        finally:
                            test_operator_http.reset(marker)
    except BaseException as error:
        liveness.failure = error
        raise
    finally:
        liveness.alive = False


@asynccontextmanager
async def open_shared_lane_host(
    store_root: Path,
    *,
    opener: LaneHostOpener = open_lane_host,
) -> AsyncIterator[LaneHost]:
    """Own the host lifespan in one dedicated task.

    Structured-concurrency cancel scopes must be entered and exited by the same
    task, while `WorkerHostLane` opens and retires its Host from different
    calls, so the whole lifespan lives in a background task coordinated by two
    events.
    """
    ready: asyncio.Future[LaneHost] = asyncio.get_running_loop().create_future()
    stop = asyncio.Event()

    async def serve() -> None:
        try:
            async with opener(store_root) as host:
                ready.set_result(host)
                await stop.wait()
        except BaseException as error:
            if not ready.done():
                ready.set_exception(error)
            raise

    server = asyncio.create_task(serve())
    host = await ready
    try:
        yield host
    finally:
        stop.set()
        await server


@asynccontextmanager
async def open_shared_served_lane_host(store_root: Path) -> AsyncIterator[LaneHost]:
    """Keep one real loopback Host alive in its dedicated owner task."""
    async with open_shared_lane_host(store_root, opener=open_served_lane_host) as host:
        yield host


def scripted_lane_host_opener(inference: QueuedInferenceServer) -> LaneHostOpener:
    """Open each lane Host on an Instance whose `LANE_MODELS` reach `inference`.

    The models are written before the Host starts: the settings Command holds
    the exclusive Instance lock, which a live Host owns.
    """

    @asynccontextmanager
    async def open_scripted(store_root: Path) -> AsyncIterator[LaneHost]:
        await write_scripted_models(store_root, inference.port, LANE_MODELS)
        # The shared lane serves tests written against the permission rules.
        run_permissions_preview(store_root)
        async with open_shared_served_lane_host(store_root) as host:
            yield host

    return open_scripted


class WorkerHostLane:
    """Own one healthy Host per xdist worker and retire tainted roots.

    The Host, and every step of the lane's own bookkeeping, runs on the loop
    thread behind `portal`, which turns for the lane's whole lifetime. A test
    therefore never drives the Host: it talks to it over loopback HTTP with
    clients bound to its own loop, and any other loop pytest runs in between
    leaves the Host running.

    The lane's opener points every Host it opens at `inference`
    (`scripted_lane_host_opener`). An Agent test loads its own turns with
    `inference.load`; a test that leaves a turn unserved, or whose Agent asked
    for one more than it loaded, fails at its finish and retires the Host.
    """

    def __init__(
        self,
        worker_root: Path,
        *,
        portal: BlockingPortal,
        opener: LaneHostOpener,
        inference: QueuedInferenceServer,
    ) -> None:
        self._worker_root = worker_root
        self._host_loop = PortalHostLoop(portal)
        self._opener = opener
        self.inference = inference
        self._stack: AsyncExitStack | None = None
        self._host: LaneHost | None = None
        self._generation = 0
        self._baseline_context_ids: frozenset[str] = frozenset()
        self._taint_reason: str | None = None
        self._test_clients: AsyncExitStack | None = None

    async def __aenter__(self) -> WorkerHostLane:
        self._worker_root.mkdir(parents=True, exist_ok=True)
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def begin_test(self) -> LaneHost:
        """Give the calling test the Host, with clients on the caller's loop."""

        hosted = await self._host_loop.run(self._begin_on_host_loop)
        clients = AsyncExitStack()
        token = InstanceApiToken(hosted.store_root).read()
        try:
            http = await clients.enter_async_context(
                served_app_client(hosted.base_url, token=token)
            )
            sdk = await clients.enter_async_context(
                Client.connect(hosted.base_url, token=token)
            )
            clients.enter_context(known_test_client(sdk, hosted.store_root))
        except BaseException:
            await clients.aclose()
            raise
        self._test_clients = clients
        return LaneHost(
            app=hosted.app,
            http=http,
            sdk=sdk,
            store_root=hosted.store_root,
            base_url=hosted.base_url,
            liveness=hosted.liveness,
            loop=self._host_loop,
        )

    async def finish_test(self) -> None:
        clients = self._test_clients
        self._test_clients = None
        if clients is not None:
            await clients.aclose()
        await self._host_loop.run(self._finish_on_host_loop)

    async def _begin_on_host_loop(self) -> LaneHost:
        if self._taint_reason is not None:
            await self._retire()
            self._taint_reason = None
        host = await self._ensure_host()
        self.inference.load(())
        try:
            with anyio.fail_after(_WORKER_LANE_CLEANUP_TIMEOUT_SECONDS):
                self._baseline_context_ids = frozenset(
                    str(summary.context_id)
                    for summary in await self._context_summaries(host)
                )
        except BaseException as error:
            self.mark_tainted(f"worker lane setup failed: {error}")
            await self._retire()
            self._baseline_context_ids = frozenset()
            raise
        return host

    async def _finish_on_host_loop(self) -> None:
        host = self._host
        if host is None:
            return
        if self._taint_reason is not None:
            await self._retire()
            self._baseline_context_ids = frozenset()
            return
        try:
            with anyio.fail_after(_WORKER_LANE_CLEANUP_TIMEOUT_SECONDS):
                self._require_alive(host)
                await self._settle_new_contexts(host)
                if await self._personal_has_active_work(host):
                    self._require_script_served()
                    await self._retire()
                    self._baseline_context_ids = frozenset()
                    return
                self._require_alive(host)
                await self._check_health(host)
                self._require_script_served()
        except BaseException as error:
            self.mark_tainted(f"worker lane cleanup failed: {error}")
            await self._retire()
            self._baseline_context_ids = frozenset()
            raise
        self._baseline_context_ids = frozenset()

    def mark_tainted(self, reason: str) -> None:
        if not reason:
            raise ValueError(
                "helpers.http_sdk_lane_app.WorkerHostLane.mark_tainted: "
                "reason=taint reason must not be empty; context=worker lane"
            )
        self._taint_reason = reason

    async def aclose(self) -> None:
        clients = self._test_clients
        self._test_clients = None
        if clients is not None:
            await clients.aclose()
        await self._host_loop.run(self._close_on_host_loop)

    async def _close_on_host_loop(self) -> None:
        await self._retire()
        # Executable package sources belong to the supplied process-owned
        # store; these per-lane Instance data can be removed after Host close.
        if self._worker_root.exists():
            remove_tree(self._worker_root)

    async def _ensure_host(self) -> LaneHost:
        host = self._host
        if host is not None:
            self._require_alive(host)
            return host
        self._generation += 1
        store_root = self._worker_root / f"host-{self._generation}" / "instance"
        store_root.parent.mkdir(parents=True, exist_ok=True)
        stack = AsyncExitStack()
        try:
            opened = await stack.enter_async_context(self._opener(store_root))
        except BaseException:
            await stack.aclose()
            raise
        self._stack = stack
        self._host = opened
        self._require_alive(opened)
        return opened

    def _require_script_served(self) -> None:
        """A test ends with exactly the turns it loaded served.

        Its Contexts are closed by now, so nothing can still take a turn: one
        left unserved is a turn the test expected and its Agent never asked
        for. A test that loaded no script scripts no Agent: a Run it wakes is
        answered as exhausted, as it would be by any unscripted endpoint.
        """
        unserved = self.inference.unserved_turns
        exhausted = self.inference.exhausted_requests
        if unserved == 0 and (exhausted == 0 or self.inference.loaded_turns == 0):
            return
        raise RuntimeError(
            "helpers.http_sdk_lane_app.WorkerHostLane: the test did not end "
            "within its loaded script; "
            f"unserved_turns={unserved} exhausted_requests={exhausted} "
            f"served_requests={self.inference.request_count}"
        )

    @staticmethod
    def _require_alive(host: LaneHost) -> None:
        liveness = host.liveness
        if liveness is None:
            return
        if liveness.alive and liveness.failure is None:
            return
        raise RuntimeError(
            "helpers.http_sdk_lane_app.WorkerHostLane: Host is not healthy; "
            f"store_root={host.store_root} failure={liveness.failure!r}"
        )

    async def _context_summaries(
        self, host: LaneHost
    ) -> tuple[DashboardContextDirectoryItemView, ...]:
        response = await host.http.get(
            "/ui-api/v1/workspaces", headers=headers("worker-lane-workspaces-list")
        )
        if response.status_code != 200:
            raise RuntimeError(
                "Worker lane workspace listing failed; "
                f"status={response.status_code} body={response.text!r}"
            )
        return DashboardContextDirectoryView.model_validate_json(response.content).items

    async def _settle_new_contexts(self, host: LaneHost) -> None:
        """Archive new workspaces, retaining the personal root."""
        summaries = await self._context_summaries(host)
        by_id = {summary.context_id: summary for summary in summaries}

        def depth(summary: DashboardContextDirectoryItemView) -> int:
            parents: set[str] = set()
            parent = summary.parent_context_id
            while parent is not None:
                if parent in parents:
                    raise ValueError("Context directory contains an ancestry cycle")
                parents.add(parent)
                ancestor = by_id.get(parent)
                parent = ancestor.parent_context_id if ancestor is not None else None
            return len(parents)

        created = sorted(
            (
                summary
                for summary in summaries
                if str(summary.context_id) not in self._baseline_context_ids
                and summary.parent_context_id is not None
            ),
            key=depth,
            reverse=True,
        )
        for summary in created:
            if summary.lifecycle is ContextLifecycle.CLOSED:
                continue
            if summary.revision is None or summary.lifecycle is None:
                raise RuntimeError(
                    f"Test Context is unavailable: {summary.context_id}: "
                    f"{summary.unavailable_reason}"
                )
            try:
                if summary.lifecycle is ContextLifecycle.CLOSING:
                    response = await host.http.get(
                        f"/api/v1/workspaces/{summary.context_id}/lifecycle",
                        params={"wait_for_archived": "true"},
                        headers=headers("worker-lane-workspace-wait"),
                    )
                else:
                    response = await host.http.post(
                        f"/api/v1/workspaces/{summary.context_id}:archive",
                        params={"wait_for_archived": "true"},
                        json={"expected_revision": summary.revision},
                        headers=headers(
                            "worker-lane-workspace-archive",
                            f"worker-lane-workspace-archive-{summary.context_id}",
                        ),
                    )
                if response.status_code == 403 and "context_not_open" in response.text:
                    # Perdura reclaimed it while this pass read the directory.
                    response = await host.http.get(
                        f"/api/v1/workspaces/{summary.context_id}/lifecycle",
                        params={"wait_for_archived": "true"},
                        headers=headers("worker-lane-workspace-wait"),
                    )
                if response.status_code != 200:
                    raise RuntimeError(
                        "Worker lane workspace archive failed; "
                        f"workspace_id={summary.context_id!r} "
                        f"status={response.status_code} body={response.text!r}"
                    )
                closed = PublicWorkspaceLifecycleView.model_validate_json(
                    response.content
                )
                if (
                    closed.workspace_id != summary.context_id
                    or closed.lifecycle is not ContextLifecycle.CLOSED
                ):
                    raise RuntimeError(
                        "Workspace archive did not confirm the released owner"
                    )
                state = await application_services(host).runtime.snapshot(
                    ContextId(str(summary.context_id))
                )
                if (
                    state.code_runs.active_inference() is not None
                    or state.code_runs.pending
                ):
                    raise RuntimeError(
                        f"Archived test Context still owns active native work: {summary.context_id}"
                    )
            except BaseException:
                try:
                    diagnostics = await host.http.get(
                        f"/ui-api/v1/contexts/{summary.context_id}/observability",
                        headers=headers("worker-lane-close-diagnostics"),
                    )
                    logger.error(
                        "Worker lane Context close failed; context_id={} diagnostics={!r}",
                        summary.context_id,
                        diagnostics.text,
                    )
                except Exception as error:
                    logger.error(
                        "Worker lane Context close diagnostic read failed; context_id={} exception_type={}",
                        summary.context_id,
                        type(error).__name__,
                    )
                raise

    async def _personal_has_active_work(self, host: LaneHost) -> bool:
        """Whether Personal still owns live work from the test."""
        runtime = application_services(host).runtime
        owner = runtime.state.contexts.personal_context_id
        if owner is None:
            return False
        state = await runtime.snapshot(ContextId(str(owner)))
        return (
            state.code_runs.active_inference() is not None
            or bool(state.code_runs.pending)
            or any(
                fact.phase in MUTATING_RUN_PHASES | {RunPhase.QUEUED}
                for fact in inference_read_facts(state)
            )
        )

    async def _check_health(self, host: LaneHost) -> None:
        response = await host.http.get(
            "/health",
            headers=headers("worker-lane-health"),
        )
        if response.status_code != 200:
            raise RuntimeError(
                "helpers.http_sdk_lane_app.WorkerHostLane._check_health: "
                "Host health endpoint failed; "
                f"status={response.status_code} body={response.text!r}"
            )

    async def _retire(self) -> None:
        stack = self._stack
        host = self._host
        self._stack = None
        self._host = None
        try:
            if stack is not None:
                try:
                    await stack.aclose()
                finally:
                    if host is not None and host.store_root.exists():
                        remove_tree(host.store_root)
        finally:
            # The next Host's first test must not inherit what this one left,
            # and with this Host stopped nothing is asking any more.
            self.inference.load(())


async def first_task_id(host: LaneHost, job_id: str, *, request_id: str) -> str:
    response = await host.http.get(
        f"/ui-api/v1/jobs/{job_id}/tasks",
        headers=headers(request_id),
    )
    if response.status_code != 200:
        raise RuntimeError(
            "_lane_app.first_task_id: Dashboard task read failed; "
            f"status={response.status_code} body={response.text!r}"
        )
    tasks = response.json()
    if not tasks:
        raise RuntimeError(
            f"_lane_app.first_task_id: Job has no Task; job_id={job_id!r}"
        )
    return str(tasks[0]["task_id"])


def application_services(host: LaneHost) -> ApplicationServices:
    """Reach the process-local Application the HTTP planes themselves invoke."""
    state = getattr(host.app.state, SERVER_STATE_KEY, None)
    if not isinstance(state, HostServerState):
        raise RuntimeError(
            "_lane_app.application_services: host server state is not initialized; "
            f"actual_type={type(state).__name__!r}"
        )
    return state.services


def call_context(request_id: str) -> BoundaryCallContext:
    return BoundaryCallContext(
        request_id=RequestId(request_id),
        principal_id=None,
        capabilities=frozenset(),
        source_plane=BoundarySourcePlane.PUBLIC,
        trace_context=BoundaryTraceContext(),
    )


def headers(request_id: str, idempotency_key: str | None = None) -> dict[str, str]:
    if idempotency_key is None:
        return {"X-Request-ID": request_id}
    return {"X-Request-ID": request_id, "Idempotency-Key": idempotency_key}


__all__ = [
    "BASE_URL",
    "LANE_MODELS",
    "LANE_RESPONSES_MODEL_ID",
    "LANE_UNSTREAMED_MODEL_ID",
    "CallerLoop",
    "HostLoop",
    "HostLoopStream",
    "LaneHost",
    "LaneHostLiveness",
    "LaneHostOpener",
    "PortalHostLoop",
    "WorkerHostLane",
    "application_services",
    "call_context",
    "first_task_id",
    "headers",
    "open_lane_host",
    "open_served_lane_host",
    "open_shared_lane_host",
    "open_shared_served_lane_host",
    "scripted_lane_host_opener",
]
