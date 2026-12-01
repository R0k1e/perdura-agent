"""Behavior tests for dashboard host startup admission.

Real sockets, no mocking of the admission seam or of psutil. The contract under
test: a taken port is refused before any resident service opens, on every
platform and without elevated privileges, and a free port yields a socket that
is already listening so the server never binds twice.
"""

from __future__ import annotations

import contextlib
import os
import signal
import socket
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import uvicorn
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.subprocess_environment import subprocess_environment
from perdura.api.http.app import create_app
from perdura.api.http.router_catalog import PLANE_ROUTERS, HttpPlane
from perdura.bootstrap import http_server as server_runner
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.transport.remote_access.contracts import LOCALHOST_IPV4
from starlette.applications import Starlette

_LOCALHOST = LOCALHOST_IPV4


@contextlib.contextmanager
def _occupied_port(host: str = _LOCALHOST) -> Iterator[int]:
    holder = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        holder.bind((host, 0))
        holder.listen(1)
        yield holder.getsockname()[1]
    finally:
        holder.close()


# Asking for port 0 lets the operating system assign one at bind time. A number
# read from a probe that was then closed belongs to whichever process binds it
# next, which on a busy host is not always this test.
_ANY_PORT = 0
# TEST-NET-1 (RFC 5737) is assigned to no interface, so binding it is refused
# whatever else the host is running.
_UNASSIGNED_ADDRESS = "192.0.2.1"


class _ObservedSocket(socket.socket):
    """A real socket that remembers whether it reached `listen`."""

    listening = False

    def listen(self, *arguments: int) -> None:
        super().listen(*arguments)
        self.listening = True


@contextlib.contextmanager
def _observed_sockets(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[list[_ObservedSocket]]:
    """Collect every socket created while the block runs, still fully real."""

    created: list[_ObservedSocket] = []

    def create(*arguments: int) -> _ObservedSocket:
        observed = _ObservedSocket(*arguments)
        created.append(observed)
        return observed

    with monkeypatch.context() as patch:
        patch.setattr(socket, "socket", create)
        yield created


@contextlib.asynccontextmanager
async def _noop_lifespan(_application: Starlette) -> AsyncIterator[None]:
    yield


class TestPortAdmission:
    def test_occupied_port_is_refused(self) -> None:
        with _occupied_port() as port:
            with pytest.raises(RuntimeError) as failure:
                server_runner.bind_listen_sockets((_LOCALHOST,), port=port)
        assert "already in use" in str(failure.value)

    def test_refusal_names_the_port_and_the_override(self) -> None:
        with _occupied_port() as port:
            with pytest.raises(RuntimeError) as failure:
                server_runner.bind_listen_sockets((_LOCALHOST,), port=port)
        message = str(failure.value)
        assert str(port) in message
        assert server_runner.PERDURA_DASHBOARD_PORT_ENV in message

    def test_refusal_names_an_occupant_this_process_may_observe(self) -> None:
        """The occupant is named whenever the caller is permitted to see it.

        A listener held by this very process is observable without elevated
        privileges on every supported host, so an unidentified occupant here
        would mean the diagnostic is asking the operating system the wrong
        question.
        """
        with _occupied_port() as port:
            with pytest.raises(RuntimeError) as failure:
                server_runner.bind_listen_sockets((_LOCALHOST,), port=port)
        message = str(failure.value)
        assert f"pid={os.getpid()}" in message

    def test_free_port_yields_a_listening_socket(self) -> None:
        sockets = server_runner.bind_listen_sockets((_LOCALHOST,), port=_ANY_PORT)
        try:
            (listener,) = sockets
            with socket.create_connection(
                listener.getsockname(), timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
            ):
                pass
        finally:
            for listener in sockets:
                listener.close()

    def test_a_failing_host_releases_the_sockets_already_bound(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The listener bound before a later host is refused is closed.

        The question is asked of the sockets the admission itself created.
        Binding the same number again afterwards would ask the whole machine
        instead, and another process may hold that number for its own reasons.
        """
        with _observed_sockets(monkeypatch) as created:
            with pytest.raises(RuntimeError):
                server_runner.bind_listen_sockets(
                    (_LOCALHOST, _UNASSIGNED_ADDRESS), port=_ANY_PORT
                )
        try:
            first, refused = created
            assert first.listening
            assert not refused.listening
            assert [listener.fileno() for listener in created] == [-1, -1]
        finally:
            for listener in created:
                listener.close()

    def test_admission_refuses_before_any_resident_service_opens(
        self,
        tmp_path: Path,
    ) -> None:
        paths = build_instance_paths(
            repo_root=tmp_path,
            instance_dir=tmp_path / "instance",
        )
        with _occupied_port() as port:
            with pytest.raises(RuntimeError):
                server_runner.run_server_on_hosts(
                    (_LOCALHOST,),
                    paths=paths,
                    shutdown_deadline=7.5,
                    port=port,
                    stop_on_stdin_eof=False,
                )
        assert [path for path in tmp_path.iterdir() if path.suffix == ".db"] == []


class TestSharedShutdownBudget:
    """The HTTP connection drain shares the shutdown budget.

    The drain closes live connections at a prompt bound so lifespan teardown
    can start. ShutdownClock still marks at Server.shutdown; remaining
    shutdown_deadline still bounds teardown.
    """

    async def test_shutdown_marks_the_clock_before_delegating(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        events: list[str] = []
        clock = ShutdownClock()
        monkeypatch.setattr(clock, "mark", lambda: events.append("marked"))

        async def _recording_super_shutdown(
            self: uvicorn.Server, sockets: object = None
        ) -> None:
            events.append("delegated")

        monkeypatch.setattr(uvicorn.Server, "shutdown", _recording_super_shutdown)
        config = uvicorn.Config(create_app(lifespan_context=_noop_lifespan))
        server = server_runner.BudgetTrackingServer(config, shutdown_clock=clock)

        await server.shutdown()

        assert events == ["marked", "delegated"]


def test_a_graceful_stop_returns_through_interpreter_cleanup() -> None:
    """SIGTERM returns this Starlette process through the statement after serve.

    Lifespan is off and the original Host resources are not started. A zero
    exit shows that this interpreter returned normally. It does not prove
    those Host resources were allocated or released.
    """

    script = """
import socket
import uvicorn
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from perdura.bootstrap.application_host import ShutdownClock
from perdura.bootstrap.http_server import BudgetTrackingServer

async def health(request):
    return PlainTextResponse("ok")

app = Starlette()
app.add_route("/health", health)
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
sock.listen(128)
config = uvicorn.Config(
    app,
    lifespan="off",
    log_config=None,
    access_log=False,
    timeout_graceful_shutdown=2,
)
server = BudgetTrackingServer(config, shutdown_clock=ShutdownClock())
original = server.startup

async def startup(sockets=None):
    await original(sockets=sockets)
    print("ready", flush=True)

server.startup = startup
server.run(sockets=[sock])
print("cleaned", flush=True)
"""
    process = subprocess.Popen(  # noqa: S603 -- fixed interpreter argv, no shell
        [sys.executable, "-c", script],
        env=subprocess_environment(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdout is not None
    assert process.stderr is not None
    try:
        ready = process.stdout.readline()
        assert ready.strip() == "ready"
        os.kill(process.pid, signal.SIGTERM)
        stdout, stderr = process.communicate(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=5)

    assert process.returncode == 0
    assert "cleaned" in stdout
    assert "leaked semaphore" not in stderr.lower()


def test_public_plane_exposes_only_versioned_api_routes() -> None:
    application = create_app(lifespan_context=_noop_lifespan)
    route_paths = set(application.openapi()["paths"])
    assert "/api/v1/contexts" in route_paths
    assert all(path.startswith("/api/v1/") for path in route_paths)


def test_dashboard_remote_access_uses_funnel_pairing_routes() -> None:
    dashboard_paths = {
        route.path
        for router in PLANE_ROUTERS[HttpPlane.DASHBOARD]
        for route in router.routes
    }
    assert "/ui-api/v1/backend/remote-access/setup" in dashboard_paths
    assert "/ui-api/v1/backend/remote-access/login" in dashboard_paths
    assert "/ui-api/v1/backend/remote-access/enable" in dashboard_paths
    assert "/ui-api/v1/backend/remote-access/disable" in dashboard_paths
    assert "/ui-api/v1/auth/pairing" in dashboard_paths
    assert "/ui-api/v1/auth/pairing/{pairing_id}" in dashboard_paths
    assert "/ui-api/v1/backend/pairing/{pairing_id}/allow" in dashboard_paths
    assert "/ui-api/v1/backend/pairing/{pairing_id}/deny" in dashboard_paths
    assert "/ui-api/v1/backend/devices/{device_id}/revoke" in dashboard_paths
    assert not any("mobile-access" in path for path in dashboard_paths)
