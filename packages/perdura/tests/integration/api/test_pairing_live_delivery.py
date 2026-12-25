"""A scanned phone reaches the desktop through the open Dashboard stream."""

import json
import signal
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path

import anyio
import httpx
import pytest
import uvicorn
from helpers.http_app import (
    bind_test_http_authority,
    create_test_http_app,
    http_app_token,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from perdura.bootstrap import http_server
from perdura.bootstrap.application_host import ShutdownClock
from perdura.infra.runtime.config import runtime_queries
from perdura.infra.transport.remote_access import tailscale_funnel
from perdura.infra.transport.remote_access.login import (
    RemoteLoginController,
    TailscaleAuthenticationObservation,
    TailscaleAuthenticationState,
)
from perdura.infra.transport.remote_access.tailscale_funnel import (
    TailscaleFunnelController,
    TailscaleFunnelState,
    TailscaleFunnelTarget,
)
from sse_starlette.sse import AppStatus

pytestmark = pytest.mark.anyio

_PHONE_ORIGIN = "https://phone.example.ts.net:8443"


@dataclass
class _Authority:
    local_url: str = "http://perdura.test"
    public_base_url: str = ""

    def state(self):
        return TailscaleFunnelState(
            enabled=True, remote_url=f"{_PHONE_ORIGIN}/dashboard/ui"
        )


async def _signed_in():
    return TailscaleAuthenticationObservation(
        state=TailscaleAuthenticationState.AUTHENTICATED
    )


async def _no_sign_in_process():
    raise AssertionError("A signed-in host starts no sign-in")


@pytest.fixture
def fake_funnel(monkeypatch):
    ready = True
    enabled = True
    probe_gate = None

    async def probe(_url):
        if probe_gate is not None:
            entered, release = probe_gate
            entered.set()
            await release.wait()
        return ready

    def build(*, task_group, port):
        async def runner(argv):
            nonlocal enabled
            if argv == ("tailscale", "funnel", "status", "--json"):
                payload = {
                    "Web": {
                        "phone.example.ts.net:8443": {
                            "Handlers": {"/": {"Proxy": f"http://127.0.0.1:{port}"}}
                        }
                    },
                    "AllowFunnel": {"phone.example.ts.net:8443": enabled},
                }
                return 0, json.dumps(payload), ""
            assert argv[:2] == ("tailscale", "funnel")
            enabled = argv[-1] != "off"
            return 0, "", ""

        listener = TailscaleFunnelController(
            target=TailscaleFunnelTarget(port=port),
            command_runner=runner,
            origin_probe=probe,
        )
        return listener, RemoteLoginController(
            task_group=task_group,
            process_factory=_no_sign_in_process,
            status_reader=_signed_in,
            on_signed_in=listener.enable,
        )

    def set_ready(value, gate=None):
        nonlocal ready, probe_gate
        ready = value
        probe_gate = gate

    monkeypatch.setattr(http_server, "build_remote_access_runtime", build)
    monkeypatch.setattr(runtime_queries, "remote_access_client_installed", lambda: True)
    return set_ready


async def _event(lines):
    async for line in lines:
        if line.startswith("data: "):
            return json.loads(line.removeprefix("data: "))
    raise AssertionError("Dashboard stream ended before delivering an event")


@pytest.mark.parametrize("decision", ["allow", "deny"])
async def test_pending_pairing_reaches_the_open_dashboard_and_phone_observes_decision(
    tmp_path: Path, fake_funnel, decision
):
    authority = _Authority()
    app = create_test_http_app(tmp_path / "instance", authority_reader=authority)

    def bind(port):
        authority.local_url = f"http://127.0.0.1:{port}"

    async with (
        app.router.lifespan_context(app),
        serve_http_app(app, before_lifespan=bind) as base_url,
    ):
        async with served_app_client(base_url, token=http_app_token(app)) as desktop:
            issued = await desktop.post(
                "/ui-api/v1/auth/pairing-codes", headers={"Idempotency-Key": "issue"}
            )
            code = issued.json()["dashboard_url"].split("#code=")[1]
            async with desktop.stream("GET", "/ui-api/v1/projections/events") as stream:
                lines = stream.aiter_lines()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    assert (await _event(lines))["kind"] == "full_refresh"
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(
                        app=app, client=("203.0.113.8", 34567)
                    ),
                    base_url=_PHONE_ORIGIN,
                ) as phone:
                    pending = await phone.post(
                        "/ui-api/v1/auth/pairing",
                        json={"code": code},
                        headers={
                            "Idempotency-Key": "scan",
                            "User-Agent": "Owner phone browser",
                        },
                    )
                    assert pending.status_code == 200
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        change = await _event(lines)
                    assert change["kind"] == "changed"
                    assert "backend" in change["families"]
                    probe_entered, release_probe = anyio.Event(), anyio.Event()
                    fake_funnel(True, (probe_entered, release_probe))
                    requests = await desktop.get("/ui-api/v1/backend/pairing")
                    device = requests.json()[0]
                    assert device["display_code"] == pending.json()["display_code"]
                    assert device["user_agent"] == "Owner phone browser"
                    assert device["source_address"] == "203.0.113.8"
                    allowed = await desktop.post(
                        f"/ui-api/v1/backend/pairing/{device['pairing_id']}/{decision}",
                        headers={"Idempotency-Key": decision},
                    )
                    assert allowed.status_code == 204
                    assert not probe_entered.is_set()
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        settled = await _event(lines)
                    assert settled["kind"] == "changed"
                    assert "backend" in settled["families"]
                    fake_funnel(True)
                    signed_in = await phone.get(
                        f"/ui-api/v1/auth/pairing/{device['pairing_id']}"
                    )
                    assert signed_in.status_code == (
                        204 if decision == "allow" else 401
                    )
                    assert (await phone.get("/ui-api/v1/auth/session")).status_code == (
                        204 if decision == "allow" else 401
                    )

                    if decision == "allow":
                        section = await phone.get(
                            "/ui-api/v1/backend/section",
                            params={"surface_kind": "web-browser"},
                        )
                        paired_id = section.json()["access"]["paired_device"][
                            "device_id"
                        ]
                        assert [
                            item["device_id"]
                            for item in section.json()["access"]["devices"]
                        ] == [paired_id]
                        revoked = await desktop.post(
                            f"/ui-api/v1/backend/devices/{paired_id}/revoke",
                            headers={"Idempotency-Key": "revoke"},
                        )
                        assert revoked.status_code == 200
                        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                            removed = await _event(lines)
                        assert removed["kind"] == "changed"
                        assert "backend" in removed["families"]
                        assert revoked.json()["devices"] == []
                        assert (
                            await phone.get("/ui-api/v1/auth/session")
                        ).status_code == 401


async def test_public_entry_opens_until_probe_answers_then_exposes_qr(
    tmp_path: Path, fake_funnel
):
    fake_funnel(False)
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app), serve_http_app(app) as base_url:
        async with served_app_client(base_url, token=http_app_token(app)) as desktop:
            opening = await desktop.post(
                "/ui-api/v1/backend/remote-access/enable",
                headers={"Idempotency-Key": "enable"},
            )
            assert opening.status_code == 200
            assert opening.json()["phase"] == "opening"
            assert opening.json()["pairing"] is None
            fake_funnel(True)
            ready = await desktop.get(
                "/ui-api/v1/backend/section", params={"surface_kind": "web-browser"}
            )
            access = ready.json()["access"]
            assert access["phase"] == "enabled"
            assert access["pairing"]["dashboard_url"].startswith(
                "https://phone.example.ts.net:8443/dashboard/ui#code="
            )


async def test_unreachable_public_entry_stops_opening_and_offers_retry(
    tmp_path, fake_funnel, monkeypatch
):
    now = 1000.0
    monkeypatch.setattr(tailscale_funnel, "monotonic", lambda: now)
    fake_funnel(False)
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app), serve_http_app(app) as base_url:
        async with served_app_client(base_url, token=http_app_token(app)) as desktop:
            opening = await desktop.post(
                "/ui-api/v1/backend/remote-access/enable",
                headers={"Idempotency-Key": "enable"},
            )
            assert opening.json()["phase"] == "opening"
            now += 61
            response = await desktop.get(
                "/ui-api/v1/backend/section", params={"surface_kind": "web-browser"}
            )
            access = response.json()["access"]
            assert access["phase"] == "failed"
            assert access["reason"]["kind"] == "funnel-origin-timeout"
            assert access["pairing"] is None
            assert access["primary_action"] == "enable"


@pytest.mark.parametrize("cancel_enable", [False, True])
async def test_section_recheck_overlaps_enable_through_one_probe_owner(
    tmp_path, fake_funnel, monkeypatch, cancel_enable
):
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        entered, release, recheck_entered = anyio.Event(), anyio.Event(), anyio.Event()
        fake_funnel(True, (entered, release))
        original_refresh = TailscaleFunnelController.refresh

        async def observe_refresh(controller):
            recheck_entered.set()
            return await original_refresh(controller)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://perdura.test",
            headers={"Authorization": f"Bearer {http_app_token(app)}"},
        ) as desktop:
            scopes, results = [], []

            async def enable():
                with anyio.CancelScope() as scope:
                    scopes.append(scope)
                    results.append(
                        await desktop.post(
                            "/ui-api/v1/backend/remote-access/enable",
                            headers={"Idempotency-Key": "overlap"},
                        )
                    )

            async def recheck():
                results.append(
                    await desktop.get(
                        "/ui-api/v1/backend/section",
                        params={"surface_kind": "web-browser"},
                    )
                )

            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                async with anyio.create_task_group() as group:
                    group.start_soon(enable)
                    await entered.wait()
                    monkeypatch.setattr(
                        TailscaleFunnelController, "refresh", observe_refresh
                    )
                    group.start_soon(recheck)
                    await recheck_entered.wait()
                    if cancel_enable:
                        scopes[0].cancel()
                    release.set()
            assert len(results) == (1 if cancel_enable else 2)
            assert all(response.status_code == 200 for response in results)
            access = next(
                response.json()["access"]
                for response in results
                if response.request.method == "GET"
            )
            assert access["phase"] == "enabled"
            assert access["pairing"] is not None


@pytest.mark.parametrize("stop_signal", [signal.SIGINT, signal.SIGTERM])
async def test_signal_shutdown_closes_an_open_dashboard_stream_before_draining(
    tmp_path: Path, fake_funnel, monkeypatch, stop_signal
):
    app = create_test_http_app(tmp_path / "instance")
    sockets = http_server.bind_listen_sockets(("127.0.0.1",), port=0)
    base_url = f"http://127.0.0.1:{sockets[0].getsockname()[1]}"
    bind_test_http_authority(app, local_url=base_url)
    server = http_server.BudgetTrackingServer(
        uvicorn.Config(
            app,
            lifespan="off",
            log_config=None,
            access_log=False,
            # A drain that held the open stream until this bound would outlast
            # the observation backstop below, so reaching `stopped` proves the
            # stream closed before draining.
            timeout_graceful_shutdown=RUNTIME_OBSERVATION_BUDGET_SECONDS * 2,
        ),
        shutdown_clock=ShutdownClock(),
    )
    ready, stopped = anyio.Event(), anyio.Event()
    original_startup = server.startup

    async def startup(sockets=None):
        await original_startup(sockets=sockets)
        ready.set()

    monkeypatch.setattr(server, "startup", startup)
    monkeypatch.setattr(server, "capture_signals", nullcontext)
    # `handle_exit` tells the SSE library that this process ends, for good: every
    # stream a later test of this worker serves would close at once.
    monkeypatch.setattr(AppStatus, "should_exit", False)

    async def run():
        try:
            await server.serve(sockets=sockets)
        finally:
            stopped.set()

    try:
        async with app.router.lifespan_context(app), anyio.create_task_group() as group:
            group.start_soon(run)
            await ready.wait()
            async with served_app_client(
                base_url, token=http_app_token(app)
            ) as desktop:
                async with desktop.stream(
                    "GET", "/ui-api/v1/projections/events"
                ) as stream:
                    lines = stream.aiter_lines()
                    assert (await _event(lines))["kind"] == "full_refresh"
                    server.handle_exit(stop_signal, None)
                    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                        await stopped.wait()
                    assert [line async for line in lines] == [""]
    finally:
        for listener in sockets:
            listener.close()
