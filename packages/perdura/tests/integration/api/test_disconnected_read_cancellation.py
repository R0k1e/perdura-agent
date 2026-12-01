"""A real non-streaming HTTP read belongs to its connected client."""

from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import pytest
from helpers.http_app import create_test_http_app, http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.served_http_app import serve_http_app, served_app_client
from perdura.app.application_boundary import BoundaryCallContext, BoundaryError
from perdura.contracts.dashboard.health import DashboardHealthReportView
from perdura.infra.diagnostics.service import HealthService
from returns.result import Result

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


async def test_tcp_disconnect_cancels_a_held_dashboard_read_without_server_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    entered = anyio.Event()
    cancelled = anyio.Event()
    release = anyio.Event()
    original_latest = HealthService.dashboard_latest

    async def held_latest(
        service: HealthService,
        context: BoundaryCallContext,
    ) -> Result[DashboardHealthReportView, BoundaryError]:
        entered.set()
        try:
            await release.wait()
        except anyio.get_cancelled_exc_class():
            cancelled.set()
            raise
        return await original_latest(service, context)

    monkeypatch.setattr(HealthService, "dashboard_latest", held_latest)
    caplog.set_level(logging.ERROR, logger="uvicorn.error")
    app = create_test_http_app(tmp_path / "instance")
    async with app.router.lifespan_context(app):
        async with serve_http_app(app) as base_url:
            address = urlsplit(base_url)
            assert address.port is not None
            client = await anyio.connect_tcp("127.0.0.1", address.port)
            try:
                await client.send(
                    (
                        "GET /ui-api/v1/health HTTP/1.1\r\n"
                        f"Host: {address.netloc}\r\n"
                        f"Authorization: Bearer {http_app_token(app)}\r\n"
                        "X-Request-ID: disconnected-read\r\n\r\n"
                    ).encode("ascii")
                )
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await entered.wait()
                await client.aclose()
                with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                    await cancelled.wait()
            finally:
                release.set()
                await client.aclose()

            async with served_app_client(
                base_url, token=http_app_token(app)
            ) as connected:
                health = await connected.get(
                    "/health", headers={"X-Request-ID": "after-disconnect"}
                )
            assert health.status_code == 200
            assert health.headers["X-Request-ID"] == "after-disconnect"

    server_errors = [
        record
        for record in caplog.records
        if record.name == "uvicorn.error" and record.levelno >= logging.ERROR
    ]
    assert server_errors == []
