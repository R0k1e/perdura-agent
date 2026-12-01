from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from loguru import logger
from opentelemetry.sdk.trace import TracerProvider
from perdura.api.http.deps import (
    SERVER_STATE_KEY,
    HostServerState,
    RequestIdMiddleware,
)
from starlette.types import Message, Receive, Scope, Send


@pytest.fixture
def captured_levels() -> Iterator[list[tuple[str, str]]]:
    """Every record at DEBUG and above as (level name, message)."""

    records: list[tuple[str, str]] = []
    sink_id = logger.add(
        lambda message: records.append(
            (message.record["level"].name, message.record["message"])
        ),
        level="DEBUG",
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


@pytest.fixture
def captured_records() -> Iterator[list[str]]:
    records: list[str] = []
    sink_id = logger.add(
        lambda message: records.append(
            f"{message.record['message']} request_id={message.record['extra'].get('request_id', '-')}"
        ),
        level="DEBUG",
    )
    try:
        yield records
    finally:
        logger.remove(sink_id)


@pytest.mark.anyio
async def test_request_without_host_state_returns_structured_unavailable() -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/jobs")
    async def jobs() -> dict[str, str]:
        raise AssertionError("route must not execute without HostServerState")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            "/jobs", headers={"X-Request-ID": "host-state-unavailable"}
        )

    assert response.status_code == 503
    assert response.headers["X-Request-ID"] == "host-state-unavailable"
    assert response.json()["detail"] == {
        "code": "unavailable",
        "message": "Host application services are unavailable.",
        "detail": None,
        "request_id": "host-state-unavailable",
    }


@pytest.mark.anyio
@pytest.mark.parametrize("supplied_id", [None, "access-probe"])
async def test_admitted_request_logs_one_access_record_carrying_its_identity(
    captured_records: list[str],
    supplied_id: str | None,
) -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    setattr(
        app.state,
        SERVER_STATE_KEY,
        HostServerState(
            services=None,
            webhook_authenticator=None,
            dashboard_url=None,
            dashboard_assets_dir=Path("/"),
            transport_authority=MagicMock(),
        ),
    )

    @app.get("/jobs")
    async def jobs(request: Request) -> dict[str, str]:
        logger.info("read admitted")
        return {"request_id": request.state.request_id}

    provider = TracerProvider()
    try:
        with provider.get_tracer(__name__).start_as_current_span("request") as span:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
            ) as client:
                response = await client.get(
                    "/jobs",
                    headers={"X-Request-ID": supplied_id} if supplied_id else {},
                )
    finally:
        provider.shutdown()

    assert response.status_code == 200
    request_id = response.headers["X-Request-ID"]
    if supplied_id is None:
        assert str(UUID(request_id)) == request_id
    else:
        assert request_id == supplied_id
    assert response.json()["request_id"] == request_id
    assert span.attributes is not None
    assert span.attributes["http.request_id"] == request_id
    assert f"read admitted request_id={request_id}" in captured_records
    access_records = [line for line in captured_records if "http.access" in line]
    assert len(access_records) == 1
    assert "method=GET" in access_records[0]
    assert "path=/jobs" in access_records[0]
    assert "status=200" in access_records[0]
    assert "duration_ms=" in access_records[0]
    assert f"request_id={request_id}" in access_records[0]


@pytest.mark.anyio
async def test_rejected_request_also_logs_one_access_record(
    captured_records: list[str],
) -> None:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)

    @app.get("/jobs")
    async def jobs() -> dict[str, str]:
        raise AssertionError("route must not execute without HostServerState")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        await client.get("/jobs", headers={"X-Request-ID": "rejected-probe"})

    access_records = [line for line in captured_records if "http.access" in line]
    assert len(access_records) == 1
    assert "status=503" in access_records[0]
    assert "request_id=rejected-probe" in access_records[0]


def _app_with_routes() -> FastAPI:
    app = FastAPI()
    app.add_middleware(RequestIdMiddleware)
    setattr(
        app.state,
        SERVER_STATE_KEY,
        HostServerState(
            services=None,
            webhook_authenticator=None,
            dashboard_url=None,
            dashboard_assets_dir=Path("/"),
            transport_authority=MagicMock(),
        ),
    )

    @app.get("/ok")
    async def ok() -> dict[str, str]:
        return {}

    @app.get("/unauthorized")
    async def unauthorized() -> None:
        raise HTTPException(status_code=401)

    @app.get("/conflict")
    async def conflict() -> None:
        raise HTTPException(status_code=409)

    @app.get("/broken")
    async def broken() -> None:
        raise HTTPException(status_code=500)

    return app


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("path", "expected_level"),
    [
        ("/ok", "DEBUG"),
        ("/unauthorized", "DEBUG"),
        ("/conflict", "INFO"),
        ("/broken", "WARNING"),
    ],
)
async def test_access_record_level_follows_what_an_operator_needs(
    captured_levels: list[tuple[str, str]],
    path: str,
    expected_level: str,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=_app_with_routes()),
        base_url="http://testserver",
    ) as client:
        await client.get(path)

    access_levels = [
        level for level, message in captured_levels if "http.access" in message
    ]
    assert access_levels == [expected_level]


@pytest.mark.anyio
async def test_a_handler_that_raises_is_a_warning_access_record(
    captured_levels: list[tuple[str, str]],
) -> None:
    app = _app_with_routes()

    @app.get("/raises")
    async def raises() -> None:
        raise RuntimeError("handler fault")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        with pytest.raises(RuntimeError):
            await client.get("/raises")

    assert [
        level for level, message in captured_levels if "http.access" in message
    ] == ["WARNING"]


@pytest.mark.anyio
async def test_a_request_abandoned_without_a_response_is_not_a_warning(
    captured_levels: list[tuple[str, str]],
) -> None:
    async def abandoning_app(scope: Scope, receive: Receive, send: Send) -> None:
        return None

    middleware = RequestIdMiddleware(abandoning_app)
    scope: Scope = {
        "type": "http",
        "method": "GET",
        "path": "/slow",
        "headers": [],
        "query_string": b"",
        "app": _app_with_routes(),
    }

    async def receive() -> Message:
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        return None

    await middleware(scope, receive, send)

    assert [
        level for level, message in captured_levels if "http.access" in message
    ] == ["DEBUG"]
