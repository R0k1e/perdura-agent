"""HTTP server composition owned by the process bootstrap boundary."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import signal
import socket
import threading
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    ExitStack,
    asynccontextmanager,
    closing,
)
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import anyio
import uvicorn
from anyio.to_thread import run_sync
from fastapi import FastAPI
from loguru import logger
from perdura.abi.observability import RuntimeStartupPhaseName
from perdura.abi.plugin.provider_stream_liveness import bind_provider_stop
from perdura.api.http.app import create_app, dashboard_contract_identity
from perdura.api.http.deps import HostServerState
from perdura.api.http.host.lifespan import host_http_lifespan
from perdura.api.http.streaming import live_stream_lifetime
from perdura.api.http.transport_authority import BoundHttpTransportAuthority
from perdura.app.app_command_ports import RunAppShellInvocation
from perdura.bootstrap.application_host import (
    DefaultApplicationServicesFactory,
    ShutdownClock,
)
from perdura.bootstrap.instance_open_check import (
    InstanceOpenReport,
    open_every_context,
)
from perdura.infra.config.host_environment import (
    PERDURA_DASHBOARD_PORT_ENV,
)
from perdura.infra.config.paths import PerduraPaths
from perdura.infra.config.sdk_environment import configure_host_sdk_environment
from perdura.infra.diagnostics.loop_watchdog import (
    LoopWatchdog,
    install_task_dump_signal,
)
from perdura.infra.diagnostics.net_port import port_owner
from perdura.infra.persistence.instance.store_layout import (
    instance_remote_access_path,
)
from perdura.infra.persistence.instance.upgrade_backup import UpgradeStartRefused
from perdura.infra.persistence.security.api_token import InstanceApiToken
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.resource.dashboard_assets import (
    DASHBOARD_ASSETS_DIR,
    dashboard_bundle_issue,
)
from perdura.infra.runtime.execution.network_routes import (
    SessionNetworkRouteResolver,
    no_session_network_routes,
)
from perdura.infra.runtime.host_restart import HostRestart, record_host_restart
from perdura.infra.telemetry.runtime_diagnostics import BindableRuntimeDiagnosticSink
from perdura.infra.telemetry.startup import active as active_startup
from perdura.infra.transport.remote_access.access import (
    BindHostSelection,
    dashboard_port_from_environment,
    dashboard_ui_url,
    log_remote_access_prerequisite,
)
from perdura.infra.transport.remote_access.backend_state import (
    RemoteAccessBackendServerState,
)
from perdura.infra.transport.remote_access.login import (
    RemoteLoginState,
    build_remote_access_runtime,
)
from perdura.kernel.operation.task_group_support import (
    run_both,
    unwrap_lone_task_group_failure,
)
from perdura.primitive.startup_collection import settle_process_startup
from starlette.applications import Starlette
from uvicorn.server import HANDLED_SIGNALS

_LISTEN_BACKLOG = 2048
_STDIN_DESCRIPTOR = 0
_STDIN_READ_BYTES = 65536
# Close live HTTP/SSE connections as soon as stop is requested so lifespan
# teardown can start. Live streams are closed before the drain, so it ends as
# soon as the last response does; this is only the bound for one that does
# not. It is positive: uvicorn reports a zero bound as an exceeded graceful
# shutdown even when no connection is open. The measured drain ceiling is
# three seconds; this window stays shorter than that cap. Remaining
# ShutdownClock budget still bounds teardown.
_HTTP_CONNECTION_DRAIN_SECONDS = 2
# A client reuses an idle connection until its own expiry (httpx: 5s). The Host
# keeps one open longer, so it never closes a connection a client is reusing.
HTTP_KEEP_ALIVE_SECONDS = 15


@asynccontextmanager
async def open_host_server_state(
    *,
    paths: PerduraPaths,
    shutdown_deadline: float,
    dashboard_port: int | None = None,
    plugin_package_roots: PluginPackageRootStore | None = None,
    shutdown_clock: ShutdownClock | None = None,
    app_shell_invocation: RunAppShellInvocation | None = None,
    task_session_network_route_resolver: SessionNetworkRouteResolver = (
        no_session_network_routes
    ),
    auto_install_dependencies: bool = True,
) -> AsyncGenerator[HostServerState]:
    """Acquire the resident services and remote-access resources atomically."""

    configure_host_sdk_environment()
    api_token = InstanceApiToken(paths.instance_dir)
    await run_sync(api_token.ensure)
    port = (
        dashboard_port_from_environment() if dashboard_port is None else dashboard_port
    )
    async with (
        unwrap_lone_task_group_failure(),
        anyio.create_task_group() as task_group,
    ):
        watchdog_diagnostics = BindableRuntimeDiagnosticSink()
        watchdog = LoopWatchdog.from_environment(
            location="host_http_server", diagnostic_sink=watchdog_diagnostics
        )
        remote_listener, remote_login = build_remote_access_runtime(
            task_group=task_group,
            port=port,
        )
        backend_server_state = RemoteAccessBackendServerState(
            remote_listener=remote_listener,
            remote_login=remote_login,
            pairing=api_token,
        )
        factory = DefaultApplicationServicesFactory(
            dashboard_port=port,
            plugin_package_roots=plugin_package_roots,
            app_shell_invocation=app_shell_invocation,
            task_session_network_route_resolver=task_session_network_route_resolver,
        )
        # The two Tailscale reads depend on nothing the services open, so they
        # run while the services open and are joined before the Host is ready.
        login_state_sender, login_state_receiver = anyio.create_memory_object_stream[
            RemoteLoginState
        ](1)

        async def read_remote_access() -> None:
            async with login_state_sender:
                login_state, _serve_state = await run_both(
                    remote_login.refresh, remote_listener.refresh
                )
                await login_state_sender.send(login_state)

        task_group.start_soon(read_remote_access)
        try:
            watchdog.start()
            task_group.start_soon(watchdog.heartbeat)
            install_task_dump_signal(asyncio.get_running_loop())
            async with (
                factory.open_http(
                    config=None,
                    store_root=paths.instance_dir,
                    shutdown_deadline=shutdown_deadline,
                    shutdown_clock=shutdown_clock,
                    backend_server_state=backend_server_state,
                    auto_install_dependencies=auto_install_dependencies,
                ) as opened,
                anyio.create_task_group() as closing_tasks,
            ):
                http_ready = active_startup().start(RuntimeStartupPhaseName.HTTP_READY)
                try:
                    with anyio.CancelScope(shield=True):
                        await run_sync(
                            watchdog_diagnostics.bind, opened.runtime_diagnostic_sink
                        )
                    api_token.bind_mutation_guard(opened.root_lease.require)
                    async with login_state_receiver:
                        login_state = await login_state_receiver.receive()
                    log_remote_access_prerequisite(login_state)
                    # Only the Host that holds the Instance takes this over.
                    await remote_listener.take_over(
                        instance_remote_access_path(paths.instance_dir),
                        opened.process_registry,
                    )
                    closing_tasks.start_soon(remote_listener.finish_closing)
                    http_ready.stop()
                    settle_process_startup()
                    active_startup().emit_host_spans()
                    # It starts at the next turn of the loop, when the Host
                    # has said that it is ready.
                    task_group.start_soon(
                        _load_beside_the_host, opened.provider_implementations
                    )
                    yield HostServerState(
                        services=opened.services,
                        webhook_authenticator=opened.webhook_authenticator,
                        dashboard_url=dashboard_ui_url("127.0.0.1", port),
                        dashboard_assets_dir=DASHBOARD_ASSETS_DIR,
                        transport_authority=BoundHttpTransportAuthority(
                            inner=remote_listener,
                            public_base_url=opened.public_base_url,
                        ),
                        api_token=api_token,
                    )
                finally:
                    http_ready.stop()
                    with anyio.CancelScope(shield=True):
                        await run_sync(watchdog.stop)
                        if opened.root_lease.available():
                            await run_sync(api_token.flush_devices)
                    # Join the retry before the services close its process broker.
                    closing_tasks.cancel_scope.cancel()
        finally:
            with anyio.CancelScope(shield=True):
                await run_sync(watchdog.stop)
            # Cancelling has to be the last thing that happens here. Any await
            # reached after this point — including one inside an enclosing
            # __aexit__ — raises Cancelled immediately, which replaces an
            # exception still unwinding and lets the task group absorb it as
            # its own cancellation.
            task_group.cancel_scope.cancel()
            logger.info("[api] host resources released")


async def _load_beside_the_host(loads: tuple[Callable[[], object], ...]) -> None:
    """Load what the first message needs on a thread no stop waits for."""

    def run() -> None:
        for load in loads:
            try:
                load()
            except Exception:
                logger.exception(
                    "[api] a provider implementation did not load; the first "
                    "request that needs it tries again"
                )

    threading.Thread(target=run, name="provider-implementations", daemon=True).start()


def installed_dashboard_issue() -> str | None:
    return dashboard_bundle_issue(DASHBOARD_ASSETS_DIR, dashboard_contract_identity())


def listener_hosts(primary_host: str) -> tuple[str, ...]:
    del primary_host
    return ("127.0.0.1",)


def log_bind_selection(selection: BindHostSelection) -> None:
    if selection.warning is not None:
        logger.info(selection.warning)
    logger.info(
        f"[api] Dashboard: {selection.dashboard_url} "
        f"Bound host: {selection.host} "
        f"Access scope: {selection.scope.value}"
    )


def bind_listen_sockets(hosts: tuple[str, ...], *, port: int) -> list[socket.socket]:
    """Bind every dashboard listener up front, refusing before services open.

    Availability is decided by the bind itself, never by identifying an
    occupant: an occupant owned by another user cannot be identified without
    privilege, while binding is authoritative on every host. Returning the
    bound sockets also closes the window between deciding a port is free and
    serving on it.
    """
    with ExitStack() as stack:
        bound = [
            stack.enter_context(closing(_bind_listener(host, port))) for host in hosts
        ]
        stack.pop_all()
    return bound


def _bind_listener(host: str, port: int) -> socket.socket:
    listen_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listen_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        listen_socket.bind((host, port))
    except OSError as cause:
        listen_socket.close()
        raise _bind_failure(host, port, cause) from cause
    listen_socket.listen(_LISTEN_BACKLOG)
    listen_socket.set_inheritable(True)
    return listen_socket


def _bind_failure(host: str, port: int, cause: OSError) -> RuntimeError:
    location = "http_server.bind_listen_sockets"
    override = f"set {PERDURA_DASHBOARD_PORT_ENV} to another port"
    if cause.errno == errno.EADDRINUSE:
        occupant = port_owner(host, port)
        if occupant is None:
            return RuntimeError(
                f"[api] location={location}; "
                f"reason={host}:{port} is already in use by a process that could not "
                f"be identified and may belong to another user; "
                f"context=name it with "
                f"'sudo lsof -nP -iTCP:{port} -sTCP:LISTEN', then stop it "
                f"or {override}"
            )
        return RuntimeError(
            f"[api] location={location}; "
            f"reason={host}:{port} is already in use by {occupant.describe()}; "
            f"context=stop that process or {override}"
        )
    if cause.errno == errno.EACCES:
        return RuntimeError(
            f"[api] location={location}; "
            f"reason=the operating system denied binding {host}:{port}; "
            f"context=ports below 1024 require elevated privileges, or {override}"
        )
    if cause.errno == errno.EADDRNOTAVAIL:
        return RuntimeError(
            f"[api] location={location}; "
            f"reason=address {host} is not available on this host; "
            f"context=the interface is absent or unconfigured, port={port}"
        )
    return RuntimeError(
        f"[api] location={location}; "
        f"reason=binding {host}:{port} failed with errno={cause.errno} "
        f"({cause.strerror}); "
        f"context={override}"
    )


class BudgetTrackingServer(uvicorn.Server):
    """Mark the shared shutdown clock the instant uvicorn begins shutting down.

    A shutdown releases what it holds or states what it kept. ``shutdown()`` runs
    exactly once, as soon as ``serve()``'s main loop observes ``should_exit``
    -- strictly before the connection drain that method performs and long
    before the ASGI lifespan shutdown event that drain gates. Marking here,
    not later inside the lifespan handler, is what lets the prompt drain
    (``timeout_graceful_shutdown``, the close bound below) and the composition
    root's own three-step teardown (``application_host.py``) share one budget
    instead of each drawing a fresh ``shutdown_deadline`` from whenever it
    happens to start running.
    """

    def __init__(
        self, config: uvicorn.Config, *, shutdown_clock: ShutdownClock
    ) -> None:
        super().__init__(config)
        self._shutdown_clock = shutdown_clock

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._shutdown_clock.mark()
        if isinstance(self.config.app, FastAPI):
            live_stream_lifetime(self.config.app).close()
        await super().shutdown(sockets=sockets)

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        """Install the same handlers uvicorn does, without re-raising the signal.

        Uvicorn restores the previous handlers and then raises the captured
        signal again. That second signal exits before the interpreter runs
        its cleanup, including the resource tracker. Stop still begins
        through ``handle_exit``; the signal ceiling is that existing main-loop
        turn, not an added wait.
        """

        if threading.current_thread() is not threading.main_thread():
            yield
            return
        original_handlers = {
            sig: signal.signal(sig, self.handle_exit) for sig in HANDLED_SIGNALS
        }
        try:
            yield
        finally:
            for sig, handler in original_handlers.items():
                signal.signal(sig, handler)


async def _stop_when_stdin_closes(server: uvicorn.Server) -> None:
    """Request the server's ordinary exit once the stdin lifeline closes.

    The supervising parent holds the pipe's only write end, so end of file
    arrives however that parent ends. Bytes it writes are not a request.
    """

    while True:
        await anyio.wait_readable(_STDIN_DESCRIPTOR)
        if not os.read(_STDIN_DESCRIPTOR, _STDIN_READ_BYTES):
            break
    logger.info("[api] stdin lifeline closed; stopping")
    server.should_exit = True


async def _stop_when_host_cannot_work(
    server: uvicorn.Server, shutdown_clock: ShutdownClock, paths: PerduraPaths
) -> None:
    """End the server once the Host cannot work, and record why it stopped.

    Any stop marks the clock; only a stop to restart carries a reason. The
    record sits outside the Instance root, so it is written even when that
    root is what was lost.
    """

    await shutdown_clock.provider_stop.wait()
    restart = shutdown_clock.restart
    if restart is None:
        return
    server.should_exit = True
    with anyio.CancelScope(shield=True):
        try:
            await run_sync(record_host_restart, paths.instance_dir, restart)
        except OSError:
            logger.exception("[host] the restart reason could not be recorded")


@dataclass(frozen=True)
class HostServed:
    """How one served Host ended: its open check, and why it asks to restart."""

    report: InstanceOpenReport | None
    restart: HostRestart | None


class _InstanceOpenCheck:
    """Open every ready Context once before readiness, then stop the server."""

    def __init__(self, instance_root: Path) -> None:
        self._instance_root = instance_root
        self.report: InstanceOpenReport | None = None
        self.finished = anyio.Event()

    async def run(self, server_state: HostServerState) -> None:
        try:
            self.report = await open_every_context(
                server_state.services.plugin_library_runtime, self._instance_root
            )
        finally:
            self.finished.set()

    async def stop_when_finished(self, server: uvicorn.Server) -> None:
        await self.finished.wait()
        logger.info("[api] Instance open check finished; stopping")
        server.should_exit = True


@asynccontextmanager
async def _open_or_refuse(
    app: Starlette,
    *,
    lifespan: Callable[[Starlette], AbstractAsyncContextManager[None]],
    refuse: Callable[[UpgradeStartRefused], None],
) -> AsyncIterator[None]:
    """Hand a refusal a person can act on to `refuse`, not to the server's log."""

    async with contextlib.AsyncExitStack() as opened:
        try:
            await opened.enter_async_context(lifespan(app))
        except UpgradeStartRefused as error:
            refuse(error)
        yield


async def serve_bound_sockets(
    sockets: list[socket.socket],
    paths: PerduraPaths,
    shutdown_deadline: float,
    stop_on_stdin_eof: bool,
    check_and_stop: bool = False,
    on_ready: Callable[[], None] | None = None,
) -> HostServed:
    """Serve an already-bound listener set until the Host is stopped."""
    if not sockets:
        raise ValueError("HTTP serving requires at least one bound listener")
    dashboard_port = sockets[0].getsockname()[1]
    shutdown_clock = ShutdownClock()
    open_check = _InstanceOpenCheck(paths.instance_dir) if check_and_stop else None
    refused: UpgradeStartRefused | None = None

    def refuse(error: UpgradeStartRefused) -> None:
        nonlocal refused
        refused = error
        server.should_exit = True

    app = await run_sync(
        partial(
            create_app,
            lifespan_context=partial(
                _open_or_refuse,
                lifespan=partial(
                    host_http_lifespan,
                    open_server_state=partial(
                        open_host_server_state,
                        paths=paths,
                        shutdown_deadline=shutdown_deadline,
                        dashboard_port=dashboard_port,
                        shutdown_clock=shutdown_clock,
                        auto_install_dependencies=not check_and_stop,
                    ),
                    after_open=None if open_check is None else open_check.run,
                    on_ready=on_ready,
                ),
                refuse=refuse,
            ),
        )
    )
    config = uvicorn.Config(
        app,
        factory=False,
        log_config=None,
        access_log=False,
        # Close live HTTP/SSE connections at a prompt bound so lifespan
        # teardown -- the step that stops execution loops and releases the
        # Instance lock -- starts immediately. uvicorn's default drain waits
        # indefinitely; sharing the full shutdown_deadline with the drain
        # delayed that teardown for the whole minute while work kept running.
        # ShutdownClock still marks at Server.shutdown; remaining
        # shutdown_deadline still bounds the teardown below.
        timeout_graceful_shutdown=_HTTP_CONNECTION_DRAIN_SECONDS,
        timeout_keep_alive=HTTP_KEEP_ALIVE_SECONDS,
    )
    server = BudgetTrackingServer(config, shutdown_clock=shutdown_clock)
    # Lifespan and request tasks inherit this binding. mark() sets the same
    # event, so a provider wait started later still notices this host's stop.
    with bind_provider_stop(shutdown_clock.provider_stop):
        async with anyio.create_task_group() as lifeline_group:
            if stop_on_stdin_eof:
                lifeline_group.start_soon(_stop_when_stdin_closes, server)
            if open_check is not None:
                lifeline_group.start_soon(open_check.stop_when_finished, server)
            lifeline_group.start_soon(
                _stop_when_host_cannot_work, server, shutdown_clock, paths
            )
            await server.serve(sockets=sockets)
            lifeline_group.cancel_scope.cancel()
    if refused is not None:
        raise refused
    return HostServed(
        report=None if open_check is None else open_check.report,
        restart=shutdown_clock.restart,
    )


def run_server_on_hosts(
    hosts: tuple[str, ...],
    *,
    paths: PerduraPaths,
    shutdown_deadline: float,
    port: int,
    stop_on_stdin_eof: bool,
    check_and_stop: bool = False,
    on_bound: Callable[[int], None] | None = None,
    on_ready: Callable[[int], None] | None = None,
) -> HostServed:
    """Serve until stopped; return the open-check report and any restart reason."""

    sockets = bind_listen_sockets(hosts, port=port)
    try:
        port = sockets[0].getsockname()[1]
        if on_bound is not None:
            on_bound(port)
        return anyio.run(
            serve_bound_sockets,
            sockets,
            paths,
            shutdown_deadline,
            stop_on_stdin_eof,
            check_and_stop,
            None if on_ready is None else partial(on_ready, port),
        )
    finally:
        for listen_socket in sockets:
            listen_socket.close()
