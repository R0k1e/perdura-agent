from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from functools import partial
from pathlib import Path
from urllib.parse import quote, urlencode

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from perdura.abi.execution.process_boundary import SandboxMode as RuntimeSandboxMode
from perdura.api.http.app import create_app
from perdura.api.http.host.lifespan import host_http_lifespan
from perdura.api.http.transport_authority import HttpTransportAuthorityReader
from perdura.app.app_command_ports import RunAppShellInvocation
from perdura.app.application_boundary import (
    BoundaryCallContext,
    BoundarySourcePlane,
    BoundaryTraceContext,
    MutationCallContext,
)
from perdura.app.config.scoped_settings_document import ScopedSettingsPatch
from perdura.app.config.sections.execution import ExecutionSettingsPatch
from perdura.app.execution.sandbox_capability import DANGEROUS_SANDBOX_CAPABILITY
from perdura.bootstrap.application_host import ShutdownClock
from perdura.bootstrap.http_server import open_host_server_state
from perdura.contracts.dashboard.runs import DashboardRunListView
from perdura.contracts.dashboard.steps import (
    DashboardRunStepDetailView,
    DashboardRunStepPage,
    DashboardRunStepView,
    DashboardStepFullContextView,
)
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.runtime.execution.network_routes import (
    RunSessionNetworkRouteResolver,
    no_run_session_network_routes,
)
from perdura.infra.runtime.stop_budget import HOST_STOP_DEADLINE_SECONDS
from perdura.kernel.context.state import ContextState
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import (
    ContextId,
    PrincipalId,
    RequestId,
    RunId,
    StepId,
)
from perdura.sdk import Client
from perdura.sdk._generated.models import (
    ContextId as PublicContextId,
)
from returns.result import Success

from helpers.host_state import host_server_state
from helpers.instance_cache import plugin_package_root_store_for_tests
from helpers.permissions_preview import state_harness_permissions

test_operator_http: contextvars.ContextVar[httpx.AsyncClient | None] = (
    contextvars.ContextVar("test_operator_http", default=None)
)

# A test Host stops within the product's own stop deadline. A hung stop still
# fails at that deadline; a slow but healthy one, such as a browser exiting on a
# loaded machine, is not a test failure.
_TEST_SHUTDOWN_DEADLINE_SECONDS = HOST_STOP_DEADLINE_SECONDS
_TEST_TRANSPORT_AUTHORITY_STATE_KEY = "perdura_test_transport_authority"
_LIVE_TEST_APPS_LOCK = threading.Lock()
# Each live Host with the loop it runs on: a worker lane's Host turns on its own
# loop thread, and its objects are only awaited there.
_LIVE_TEST_APPS: dict[Path, tuple[FastAPI, asyncio.AbstractEventLoop]] = {}
# The store each open test client talks to, so a helper given only the client
# can read that Host's committed state.
_TEST_CLIENT_ROOTS: dict[int, Path] = {}


class _TestTransportState:
    remote_url: str | None = None


class _TestTransportAuthority:
    def __init__(self) -> None:
        self._local_url = "http://perdura.test"
        self._public_base_url = ""

    @property
    def local_url(self) -> str:
        return self._local_url

    @property
    def public_base_url(self) -> str:
        return self._public_base_url

    def state(self) -> _TestTransportState:
        return _TestTransportState()

    def bind_local_url(self, local_url: str) -> None:
        if not local_url.startswith("http://127.0.0.1:"):
            raise ValueError(
                "Test HTTP authority binding requires an ephemeral loopback URL."
            )
        self._local_url = local_url


def _effective_test_authority(
    provided: HttpTransportAuthorityReader | None,
    test_authority: _TestTransportAuthority,
) -> HttpTransportAuthorityReader:
    if provided is not None:
        return provided
    return test_authority


def create_test_http_app(
    store_root: Path,
    *,
    authority_reader: HttpTransportAuthorityReader | None = None,
    app_shell_invocation: RunAppShellInvocation | None = None,
    task_session_network_route_resolver: RunSessionNetworkRouteResolver = (
        no_run_session_network_routes
    ),
    shutdown_clock: ShutdownClock | None = None,
    shutdown_deadline: float | None = None,
    dashboard_port: int | None = None,
) -> FastAPI:
    state_harness_permissions(store_root)
    paths = build_instance_paths(
        repo_root=Path.cwd(),
        instance_dir=store_root,
    )
    test_authority = _TestTransportAuthority()
    effective_authority = _effective_test_authority(
        authority_reader,
        test_authority,
    )
    inner_lifespan = partial(
        host_http_lifespan,
        open_server_state=partial(
            open_host_server_state,
            paths=paths,
            dashboard_port=dashboard_port,
            plugin_package_roots=plugin_package_root_store_for_tests(),
            shutdown_deadline=(
                _TEST_SHUTDOWN_DEADLINE_SECONDS
                if shutdown_deadline is None
                else shutdown_deadline
            ),
            shutdown_clock=shutdown_clock,
            app_shell_invocation=app_shell_invocation,
            task_session_network_route_resolver=task_session_network_route_resolver,
        ),
    )
    resolved_root = store_root.expanduser().resolve(strict=False)

    @asynccontextmanager
    async def lifespan_context(app: FastAPI) -> AsyncIterator[None]:
        async with inner_lifespan(app):
            with _LIVE_TEST_APPS_LOCK:
                _LIVE_TEST_APPS[resolved_root] = (app, asyncio.get_running_loop())
            try:
                yield
            finally:
                with _LIVE_TEST_APPS_LOCK:
                    _LIVE_TEST_APPS.pop(resolved_root, None)

    app = create_app(
        authority_reader=effective_authority,
        lifespan_context=lifespan_context,
    )
    if authority_reader is None:
        setattr(
            app.state,
            _TEST_TRANSPORT_AUTHORITY_STATE_KEY,
            test_authority,
        )
    return app


def bind_test_http_authority(app: FastAPI, *, local_url: str) -> None:
    authority = getattr(
        app.state,
        _TEST_TRANSPORT_AUTHORITY_STATE_KEY,
        None,
    )
    if not isinstance(authority, _TestTransportAuthority):
        return
    authority.bind_local_url(local_url)


def _test_app_request_base_url(app: FastAPI) -> str:
    authority = getattr(
        app.state,
        _TEST_TRANSPORT_AUTHORITY_STATE_KEY,
        None,
    )
    if isinstance(authority, _TestTransportAuthority):
        return authority.local_url
    return "http://perdura.test"


def http_app_token(app: FastAPI) -> str:
    token = host_server_state(app).api_token
    if token is None:
        raise RuntimeError("A test Host must own its Instance API token.")
    return token.read()


@contextmanager
def open_test_http_sync_client(
    app: FastAPI,
    *,
    follow_redirects: bool = True,
) -> Iterator[TestClient]:
    with TestClient(
        app,
        base_url="http://perdura.test",
        follow_redirects=follow_redirects,
    ) as client:
        client.headers["Authorization"] = f"Bearer {http_app_token(app)}"
        yield client


@asynccontextmanager
async def open_test_http_client(
    store_root: Path,
    *,
    configure_dashboard: Callable[[httpx.AsyncClient], Awaitable[None]] | None = None,
    sandbox: RuntimeSandboxMode | None = None,
) -> AsyncIterator[Client]:
    app = create_test_http_app(store_root)
    async with app.router.lifespan_context(app):
        if sandbox is not None:
            state = host_server_state(app)
            operator = MutationCallContext(
                call=BoundaryCallContext(
                    request_id=RequestId("test-operator-sandbox"),
                    principal_id=PrincipalId("local-cli"),
                    capabilities=frozenset({DANGEROUS_SANDBOX_CAPABILITY}),
                    source_plane=BoundarySourcePlane.LOCAL_CLI,
                    trace_context=BoundaryTraceContext(),
                ),
                idempotency_key=IdempotencyKey("test-operator-sandbox"),
            )
            configured = await state.services.settings.dashboard_patch_instance(
                operator,
                state.services.runtime,
                ScopedSettingsPatch(execution=ExecutionSettingsPatch(sandbox=sandbox)),
            )
            assert isinstance(configured, Success), configured
        token = InstanceApiToken(store_root).read()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            base_url="http://perdura.test",
            transport=transport,
            headers={"Authorization": f"Bearer {token}"},
        ) as dashboard:
            if configure_dashboard is not None:
                await configure_dashboard(dashboard)
            marker = test_operator_http.set(dashboard)
            try:
                async with Client.connect(
                    "http://perdura.test",
                    transport=transport,
                    token=token,
                ) as client:
                    with known_test_client(client, store_root):
                        yield client
            finally:
                test_operator_http.reset(marker)


async def read_test_run_steps(
    store_root: Path,
    context_id: ContextId | PublicContextId,
    run_id: RunId,
) -> list[DashboardRunStepView]:
    context_text = (
        str(context_id.root)
        if isinstance(context_id, PublicContextId)
        else str(context_id)
    )
    run_text = str(run_id)
    path = f"/ui-api/v1/contexts/{context_text}/runs/{run_text}/steps"
    steps: list[DashboardRunStepView] = []
    after: StepId | None = None
    while True:
        page_path = path if after is None else f"{path}?{urlencode({'after': after})}"
        content = await _read_test_dashboard_response(store_root, path=page_path)
        page = DashboardRunStepPage.model_validate_json(content)
        steps.extend(page.items)
        if page.next_after is None:
            return steps
        after = page.next_after


async def read_test_context_steps(
    store_root: Path, context_id: ContextId | PublicContextId
) -> list[DashboardRunStepView]:
    """Read all retained execution Steps through their exact Dashboard references."""

    context_text = (
        str(context_id.root)
        if isinstance(context_id, PublicContextId)
        else str(context_id)
    )
    content = await _read_test_dashboard_response(
        store_root, path=f"/ui-api/v1/contexts/{context_text}/runs"
    )
    executions = DashboardRunListView.model_validate_json(content)
    steps = [
        step
        for execution in executions.items
        for step in await read_test_run_steps(store_root, context_id, execution.run_id)
    ]
    return sorted(steps, key=lambda step: step.step_seq)


async def read_test_run_step_detail(
    store_root: Path,
    context_id: ContextId | PublicContextId,
    run_id: RunId,
    step_id: StepId,
) -> DashboardRunStepDetailView:
    context_text = (
        str(context_id.root)
        if isinstance(context_id, PublicContextId)
        else str(context_id)
    )
    run_text = str(run_id)
    content = await _read_test_dashboard_response(
        store_root,
        path=(
            f"/ui-api/v1/contexts/{context_text}/runs/{run_text}/steps/{step_id}/detail"
        ),
    )
    return DashboardRunStepDetailView.model_validate_json(content)


async def read_test_context_step_detail(
    store_root: Path, context_id: ContextId | PublicContextId, step_id: StepId
) -> DashboardRunStepDetailView:
    steps = await read_test_context_steps(store_root, context_id)
    step = next(item for item in steps if item.step_id == step_id)
    return await read_test_run_step_detail(store_root, context_id, step.run_id, step_id)


async def read_test_context_step_context(
    store_root: Path, context_id: ContextId | PublicContextId, step_id: StepId
) -> DashboardStepFullContextView:
    steps = await read_test_context_steps(store_root, context_id)
    step = next(item for item in steps if item.step_id == step_id)
    return await read_test_run_step_context(
        store_root, context_id, step.run_id, step_id
    )


async def read_test_run_step_context(
    store_root: Path,
    context_id: ContextId | PublicContextId,
    run_id: RunId,
    step_id: StepId,
) -> DashboardStepFullContextView:
    context_text = (
        str(context_id.root)
        if isinstance(context_id, PublicContextId)
        else str(context_id)
    )
    run_text = str(run_id)
    content = await _read_test_dashboard_response(
        store_root,
        path=(
            f"/ui-api/v1/contexts/{context_text}/runs/{run_text}/steps/{step_id}/full-context"
        ),
    )
    return DashboardStepFullContextView.model_validate_json(content)


async def read_test_contextdir_file(
    store_root: Path,
    context_id: ContextId | PublicContextId,
    path: str,
) -> bytes:
    """One file under the Context's private directory, me.agentdir, through Public HTTP."""

    context_text = (
        str(context_id.root)
        if isinstance(context_id, PublicContextId)
        else str(context_id)
    )
    request = (
        f"/api/v1/contexts/{quote(context_text, safe='')}"
        "/files/content"
        f"?{urlencode({'root': 'agent', 'path': path})}"
    )
    try:
        return await _read_test_dashboard_response(store_root, path=request)
    except httpx.HTTPStatusError as error:
        if error.response.status_code != httpx.codes.CONFLICT:
            raise
    # The Host was closing the returned workspace, which changes what the read
    # was admitted against. A close happens once, so one more read answers.
    return await _read_test_dashboard_response(store_root, path=request)


@contextmanager
def known_test_client(client: Client, store_root: Path) -> Iterator[None]:
    """Record which live test Host an open client talks to, while it is open."""

    _TEST_CLIENT_ROOTS[id(client)] = store_root
    try:
        yield
    finally:
        _TEST_CLIENT_ROOTS.pop(id(client), None)


async def read_client_context_state(
    client: Client, context_id: ContextId
) -> ContextState:
    """Read committed Context state of the Host an open test client talks to."""

    store_root = _TEST_CLIENT_ROOTS.get(id(client))
    if store_root is None:
        # A client the test connected itself talks to the one Host it started on
        # its own loop; a lane Host runs on another.
        loop = asyncio.get_running_loop()
        with _LIVE_TEST_APPS_LOCK:
            live_roots = tuple(
                root for root, (_, owner) in _LIVE_TEST_APPS.items() if owner is loop
            )
        if len(live_roots) != 1:
            raise RuntimeError("The client names none of several live test Hosts")
        (store_root,) = live_roots
    return await read_test_context_state(store_root, context_id)


async def read_test_context_state(
    store_root: Path, context_id: ContextId
) -> ContextState:
    """Read committed Context state through the explicitly owned Host lifetime.

    For recorded facts no public plane projects, such as an Operation deadline.
    The store must belong to a currently live test Host.
    """

    app, host_loop = _live_test_app(store_root)
    read = host_server_state(app).services.runtime.snapshot(context_id)
    if host_loop is asyncio.get_running_loop():
        return await read
    return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(read, host_loop))


def _live_test_app(store_root: Path) -> tuple[FastAPI, asyncio.AbstractEventLoop]:
    resolved_root = store_root.expanduser().resolve(strict=False)
    with _LIVE_TEST_APPS_LOCK:
        live = _LIVE_TEST_APPS.get(resolved_root)
    if live is None:
        raise RuntimeError(
            f"A live test Host is required to read store {resolved_root}"
        )
    return live


async def _read_test_dashboard_response(store_root: Path, *, path: str) -> bytes:
    app, _ = _live_test_app(store_root)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        base_url=_test_app_request_base_url(app),
        transport=transport,
        headers={"Authorization": f"Bearer {InstanceApiToken(store_root).read()}"},
    ) as client:
        response = await client.get(path)
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        error.add_note(f"Boundary response: {response.text}")
        raise
    return response.content
