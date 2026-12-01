"""Real Host regression for runtime health-check event-loop starvation.

The runtime health profile reaches a synchronous Playwright launch probe that
runs a subprocess with a 60s ceiling. Reaching it from an asynchronous request
handler without leaving the event loop stops every other Host activity for as
long as that probe runs: the HTTP plane, the ZMQ hub's heartbeat, and every
Job/Task actor.

The probe's real duration depends on what Playwright is installed on the host,
which is not a property this contract is about. The probe is therefore held
until the health request answers. What is real here is everything that
decides whether the Host stays schedulable: the served HTTP app, the route, the
application service, and the profile composition that calls the probe.
"""

from __future__ import annotations

from pathlib import Path
from threading import Event

import anyio
import httpx
import pytest
from fastapi import FastAPI
from helpers.http_app import create_test_http_app, http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_registries import build_test_provider_registry
from helpers.served_http_app import serve_http_app, served_app_client
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.api.http.deps import get_health_service
from perdura.contracts.config.models import ModelSettingsView
from perdura.contracts.dashboard.setup import ProviderTestRequest, ProviderTestResponse
from perdura.infra.config.paths import build_instance_paths
from perdura.infra.config.store import ConfigStore
from perdura.infra.diagnostics.service import HealthService
from perdura.infra.setup import playwright_runtime_probe
from perdura.primitive.health import HealthProfile

pytestmark = pytest.mark.anyio


class _PluginRegistryStub:
    def __init__(self) -> None:
        self._provider_registry = build_test_provider_registry()

    def resolve_provider_capability(self, provider_name: str):
        return self._provider_registry.resolve_capability(
            provider_name,
            chain=INSTANCE_CONFIGURATION_CHAIN,
        )


class _SetupServiceStub:
    def __init__(self) -> None:
        self.plugin_registry = _PluginRegistryStub()
        self._model_settings = ModelSettingsView()

    def read_model_settings(self) -> ModelSettingsView:
        return self._model_settings

    def resolve_secret_value(self, name: str | None) -> str | None:
        del name
        return None

    async def test_provider(self, request: ProviderTestRequest) -> ProviderTestResponse:
        del request
        raise AssertionError(
            "location=_SetupServiceStub.test_provider "
            "cause=the runtime profile must not run a live provider test"
        )


def _blocking_probe_result(
    entered: Event, released: Event
) -> playwright_runtime_probe.PlaywrightProbeResult:
    """Hold the probe until the health response is observed."""
    entered.set()
    if not released.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
        raise TimeoutError("Health request never released the held probe")
    return playwright_runtime_probe.PlaywrightProbeResult(
        status=playwright_runtime_probe.PlaywrightProbeStatus.OK,
        package_version="0.0.0-test",
        executable_path="/nonexistent/test-chromium",
        reason=None,
    )


def _health_app(tmp_path: Path) -> FastAPI:
    storage = ConfigStore(
        build_instance_paths(repo_root=tmp_path, instance_dir=tmp_path / ".perdura")
    )
    service = HealthService(
        storage=storage,
        dashboard_assets_dir=tmp_path / "dashboard",
        setup_service=_SetupServiceStub(),
    )
    app = create_test_http_app(tmp_path / ".perdura")
    app.dependency_overrides[get_health_service] = lambda: service
    return app


async def _post_runtime_check(
    raw: httpx.AsyncClient,
    result_sender: anyio.abc.ObjectSendStream[httpx.Response],
) -> None:
    response = await raw.post(
        "/ui-api/v1/health/check",
        json={"profile": HealthProfile.RUNTIME.value},
        headers={"X-Request-ID": "health-runtime-responsiveness-check"},
    )
    await result_sender.send(response)


def _fetch_health_sync(
    base_url: str, probe_entered: Event, probe_released: Event, client_ready: Event
) -> tuple[httpx.Response, bool]:
    """GET /health once the probe blocks; say whether it was still blocking.

    A loop held by the probe answers only after the probe returns. Whether the
    answer arrived inside the probe's window is the schedulability fact; a
    round trip's wall-clock time is not, because it also counts connection setup
    and thread scheduling that CPU contention stretches.
    """

    with httpx.Client(
        base_url=base_url, timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS
    ) as client:
        client_ready.set()
        if not probe_entered.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS):
            raise AssertionError("The runtime profile never entered its probe")
        response = client.get(
            "/health",
            headers={"X-Request-ID": "health-runtime-responsiveness-health"},
        )
        return response, not probe_released.is_set()


async def _fetch_health(
    base_url: str,
    probe_entered: Event,
    probe_released: Event,
    client_ready: Event,
    result_sender: anyio.abc.ObjectSendStream[tuple[httpx.Response, bool]],
) -> None:
    result = await anyio.to_thread.run_sync(
        _fetch_health_sync, base_url, probe_entered, probe_released, client_ready
    )
    await result_sender.send(result)


async def test_runtime_health_check_keeps_host_event_loop_schedulable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A runtime health check must not monopolize the Host event loop."""

    app = _health_app(tmp_path)
    async with app.router.lifespan_context(app), serve_http_app(app) as base_url:
        async with served_app_client(base_url, token=http_app_token(app)) as raw:
            probe_entered = Event()
            probe_released = Event()
            client_ready = Event()
            monkeypatch.setattr(
                playwright_runtime_probe.SubprocessPlaywrightRuntimeProbe,
                "probe",
                lambda self: _blocking_probe_result(probe_entered, probe_released),
            )
            check_sender, check_receiver = anyio.create_memory_object_stream[
                httpx.Response
            ](1)
            health_sender, health_receiver = anyio.create_memory_object_stream[
                tuple[httpx.Response, bool]
            ](1)
            async with anyio.create_task_group() as task_group:
                task_group.start_soon(
                    _fetch_health,
                    base_url,
                    probe_entered,
                    probe_released,
                    client_ready,
                    health_sender,
                )
                assert await anyio.to_thread.run_sync(
                    client_ready.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
                )
                task_group.start_soon(_post_runtime_check, raw, check_sender)
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    try:
                        (
                            health_response,
                            answered_while_probing,
                        ) = await health_receiver.receive()
                    finally:
                        probe_released.set()
                    check_response = await check_receiver.receive()
                assert check_response.status_code == 200, check_response.text
                if not answered_while_probing:
                    raise AssertionError(
                        "location=test_runtime_health_check_keeps_host_event_loop_"
                        "schedulable "
                        "cause=GET /health was answered only after the runtime "
                        "health profile's synchronous probe returned "
                        f"check_status={check_response.status_code} "
                        f"health_response={health_response!r} "
                        "expected=the HTTP event loop answers while the probe blocks"
                    )
                if health_response.status_code != 200:
                    raise AssertionError(
                        "location=test_runtime_health_check_keeps_host_event_loop_"
                        "schedulable "
                        f"cause=unexpected health response; response={health_response!r} "
                        "expected=status=200"
                    )
            await check_sender.aclose()
            await check_receiver.aclose()
            await health_sender.aclose()
            await health_receiver.aclose()


pytestmark = [pytestmark, pytest.mark.contract_family("public.api")]
