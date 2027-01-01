"""HTTP planes classify new requests and in-flight streams when the Host stops."""

from __future__ import annotations

import anyio
import httpx
import pytest
from perdura.api.http.plane_policy import HttpPlanePolicyMiddleware
from perdura.api.http.streaming import LiveStreamLifetime, ServerSentEventResponse
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

pytestmark = pytest.mark.anyio


def _app(
    *, with_middleware: bool = True
) -> tuple[Starlette, LiveStreamLifetime, anyio.Event]:
    stream_entered = anyio.Event()
    lifetime = LiveStreamLifetime()

    async def ping(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    async def stream(_request: Request) -> ServerSentEventResponse:
        async def body():
            stream_entered.set()
            yield "event: ready\ndata: {}\n\n"
            await anyio.sleep_forever()

        return ServerSentEventResponse(body())

    app = Starlette(
        routes=[
            Route("/api/v1/ping", ping),
            Route("/ui-api/v1/stream", stream),
        ]
    )
    app.state.live_stream_lifetime = lifetime
    if with_middleware:
        app.add_middleware(HttpPlanePolicyMiddleware)
    return app, lifetime, stream_entered


async def test_a_stopping_host_rejects_requests_as_unavailable_stopping() -> None:
    app, lifetime, _entered = _app()
    lifetime.close()

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        response = await client.get("/api/v1/ping", headers={"X-Request-ID": "req-1"})

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["code"] == "unavailable"
    assert "stopping" in detail["message"].lower()


async def test_an_in_flight_stream_closes_cleanly_when_the_host_stops() -> None:
    app, lifetime, stream_entered = _app(with_middleware=False)
    received: list[str] = []

    async def consume() -> None:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
        ) as client:
            async with client.stream("GET", "/ui-api/v1/stream") as response:
                assert response.status_code == 200
                async for line in response.aiter_lines():
                    received.append(line)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(consume)
        await stream_entered.wait()
        lifetime.close()

    assert any("event: ready" in line for line in received)
