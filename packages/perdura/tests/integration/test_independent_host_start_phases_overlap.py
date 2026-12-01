"""Independent Host start phases run at the same time and join before ready.

Explicit entry and release gates observe overlap while declaration preparation
is held, without relying on elapsed time to keep independent work in flight.
"""

from __future__ import annotations

import tempfile
import threading
from collections.abc import Iterable
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import anyio
import httpx
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.process_boundary import ResolvedProcessBoundary
from perdura.abi.observability import RuntimeStartupPhaseName, RuntimeStatsView
from perdura.bootstrap import host_runtime_services
from perdura.infra.plugin.package_archive import CanonicalPluginPackage
from perdura.infra.plugin.package_root_store import PluginPackageRootStore
from perdura.infra.runtime.sandbox import process_boundary_resolver
from perdura.infra.runtime.sandbox.process_boundary_resolver import (
    ProcessBoundaryResolver,
)
from perdura.infra.setup.playwright_runtime_probe import (
    PlaywrightProbeResult,
    SubprocessPlaywrightRuntimeProbe,
)
from perdura.infra.telemetry import startup
from perdura.infra.transport.remote_access.login import (
    RemoteLoginController,
    RemoteLoginState,
)
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelState,
)


class _BoundaryRefused(RuntimeError):
    """The resolver's own failure, which the start must surface unchanged."""


class _PhaseGates:
    def __init__(self) -> None:
        self.expected = frozenset(
            (
                "declarations",
                "boundary",
                "browser",
                "tailscale-login",
                "tailscale-funnel",
            )
        )
        self.entered: set[str] = set()
        self.finished: set[str] = set()
        self.all_entered = anyio.Event()
        self.async_release = anyio.Event()
        self.thread_release = threading.Event()

    def mark_entered(self, name: str) -> None:
        self.entered.add(name)
        if self.entered == self.expected:
            self.all_entered.set()

    async def hold(self, name: str) -> None:
        self.mark_entered(name)
        await self.async_release.wait()

    def hold_from_thread(self, name: str) -> None:
        anyio.from_thread.run_sync(self.mark_entered, name)
        if not self.thread_release.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise TimeoutError(f"Startup phase gate was not released: {name}")

    def release(self) -> None:
        self.async_release.set()
        self.thread_release.set()


def _hold_phases(monkeypatch: pytest.MonkeyPatch, gates: _PhaseGates) -> None:
    prepare = host_runtime_services.prepare_builtin_plugin_declarations
    resolve = ProcessBoundaryResolver.resolve
    probe = SubprocessPlaywrightRuntimeProbe.probe
    login_refresh = RemoteLoginController.refresh
    serve_refresh = TailscaleFunnelController.refresh

    def held_prepare(
        store: PluginPackageRootStore,
        packages: Iterable[CanonicalPluginPackage],
        *,
        names: frozenset[str] | None = None,
    ) -> None:
        gates.hold_from_thread("declarations")
        prepare(store, packages, names=names)
        anyio.from_thread.run_sync(gates.finished.add, "declarations")

    async def held_resolve(self: ProcessBoundaryResolver) -> ResolvedProcessBoundary:
        await gates.hold("boundary")
        resolved = await resolve(self)
        gates.finished.add("boundary")
        return resolved

    def held_probe(self: SubprocessPlaywrightRuntimeProbe) -> PlaywrightProbeResult:
        gates.hold_from_thread("browser")
        result = probe(self)
        anyio.from_thread.run_sync(gates.finished.add, "browser")
        return result

    async def held_login(self: RemoteLoginController) -> RemoteLoginState:
        await gates.hold("tailscale-login")
        state = await login_refresh(self)
        gates.finished.add("tailscale-login")
        return state

    async def held_serve(self: TailscaleFunnelController) -> TailscaleFunnelState:
        await gates.hold("tailscale-funnel")
        state = await serve_refresh(self)
        gates.finished.add("tailscale-funnel")
        return state

    monkeypatch.setattr(
        host_runtime_services, "prepare_builtin_plugin_declarations", held_prepare
    )
    monkeypatch.setattr(ProcessBoundaryResolver, "resolve", held_resolve)
    monkeypatch.setattr(SubprocessPlaywrightRuntimeProbe, "probe", held_probe)
    monkeypatch.setattr(RemoteLoginController, "refresh", held_login)
    monkeypatch.setattr(TailscaleFunnelController, "refresh", held_serve)


@pytest.mark.anyio
@pytest.mark.parametrize("wall_step_ns", (-1_000_000_000, 1_000_000_000))
async def test_a_wall_clock_adjustment_preserves_host_startup_and_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    wall_step_ns: int,
    diagnostic_runtime_cache: Path,
) -> None:
    epoch_ns = 1_793_935_687_599_948_000
    wall_clock = count(epoch_ns, wall_step_ns)
    monkeypatch.setattr(startup, "time_ns", lambda: next(wall_clock))
    app = create_test_http_app(tmp_path / "instance")

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            response = await client.get("/ui-api/v1/diagnostics/system")

    assert response.status_code == 200, response.text
    stats = RuntimeStatsView.model_validate(response.json())
    store_open = next(
        phase
        for phase in stats.startup.phases
        if phase.name is RuntimeStartupPhaseName.STORE_OPEN
    )
    assert store_open.start_ns >= epoch_ns
    assert store_open.end_ns >= store_open.start_ns
    assert store_open.duration_ns == store_open.end_ns - store_open.start_ns


@pytest.mark.anyio
async def test_the_start_runs_its_independent_phases_together_before_ready(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gates = _PhaseGates()
    _hold_phases(monkeypatch, gates)
    app = create_test_http_app(tmp_path / "instance")
    ready = anyio.Event()
    finish = anyio.Event()

    async def start_host() -> None:
        async with app.router.lifespan_context(app):
            assert gates.finished == gates.expected
            ready.set()
            await finish.wait()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(start_host)
        try:
            with anyio.move_on_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                await gates.all_entered.wait()
            entered_before_release = frozenset(gates.entered)
            assert not ready.is_set()
        finally:
            gates.release()
        await ready.wait()
        finish.set()

    assert entered_before_release == gates.expected


@pytest.mark.anyio
async def test_a_refused_boundary_fails_the_start_as_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def refused(self: ProcessBoundaryResolver) -> ResolvedProcessBoundary:
        del self
        raise _BoundaryRefused

    monkeypatch.setattr(ProcessBoundaryResolver, "resolve", refused)
    app = create_test_http_app(tmp_path / "instance")

    with pytest.raises(_BoundaryRefused):
        async with app.router.lifespan_context(app):
            pytest.fail("a Host whose boundary was refused reached ready")


@pytest.mark.anyio
async def test_a_failed_optional_sandbox_probe_keeps_long_path_diagnostics_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temporary = tmp_path / ("long-temporary-directory-" * 6)
    temporary.mkdir()
    monkeypatch.setenv("TMPDIR", str(temporary))
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    monkeypatch.setattr(
        process_boundary_resolver, "platform", SimpleNamespace(system=lambda: "Darwin")
    )
    original_which = process_boundary_resolver.shutil.which
    monkeypatch.setattr(
        process_boundary_resolver,
        "shutil",
        SimpleNamespace(
            which=lambda command: "/usr/bin/false"
            if command == "sandbox-exec"
            else original_which(command)
        ),
    )
    app = create_test_http_app(tmp_path / ("long-instance-directory-" * 6))

    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as client:
            response = await client.post(
                "/ui-api/v1/health/check", json={"profile": "runtime"}
            )

    assert response.status_code == 200, response.text
    sandbox = next(
        item for item in response.json()["items"] if item["id"] == "runtime.sandbox"
    )
    assert sandbox["code"] == "seatbelt_probe_failed"
    assert sandbox["status"] == "failed"


pytestmark = pytest.mark.contract_family("runtime.host")
