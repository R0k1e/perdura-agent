"""An open SSE stream is admitted against its plane's STREAM budget.

Drives a started Host's real ``create_app`` assembly as an ASGI application, so
the plane policy middleware sits where production puts it: between the
request-id middleware and Starlette's exception middleware, not directly above a
router. The streams are the Dashboard's real instance projection-change
streams; with nothing changing they stay open until the client disconnects.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import anyio
import anyio.abc
import pytest
from fastapi import FastAPI
from helpers.http_app import create_test_http_app, http_app_token
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.api.http.plane_policy import HTTP_PLANE_POLICIES
from perdura.api.http.router_catalog import HttpPlane
from perdura.contracts.public.problem import (
    PlaneSaturationDetail,
    RemoteProblemBudget,
    RemoteProblemEnvelope,
)
from starlette.types import Message, Scope

_STREAM_PATH = "/ui-api/v1/projections/events"
_ORDINARY_PATH = "/ui-api/v1/openapi.json"
_DASHBOARD = HTTP_PLANE_POLICIES[HttpPlane.DASHBOARD]

pytestmark = [pytest.mark.anyio, pytest.mark.contract_family("public.api")]


def _scope(path: str, token: str) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"perdura.test"),
            (b"x-request-id", b"request-1"),
            (b"authorization", f"Bearer {token}".encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("perdura.test", 80),
    }


@dataclass
class _Exchange:
    """One ASGI request whose response start and body are observable."""

    started: anyio.Event = field(default_factory=anyio.Event)
    status: int | None = None
    body: bytearray = field(default_factory=bytearray)


async def _run(
    app: FastAPI,
    path: str,
    exchange: _Exchange,
    disconnect: anyio.Event,
) -> None:
    request_sent = False
    multiplexed = path == "/ui-api/v1/events/stream"
    scope = _scope(path, http_app_token(app))
    if multiplexed:
        scope["method"] = "POST"
        scope["headers"].append((b"content-type", b"application/json"))
    body = (
        json.dumps({"subscriptions": [{"url": _STREAM_PATH}]}).encode()
        if multiplexed
        else b""
    )

    async def receive() -> Message:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            exchange.status = message["status"]
            exchange.started.set()
        elif message["type"] == "http.response.body":
            exchange.body.extend(message.get("body", b""))

    await app(scope, receive, send)


async def _open_stream(
    task_group: anyio.abc.TaskGroup,
    app: FastAPI,
    disconnect: anyio.Event,
    stream_path: str,
) -> _Exchange:
    exchange = _Exchange()
    task_group.start_soon(_run, app, stream_path, exchange, disconnect)
    await exchange.started.wait()
    return exchange


async def _request(app: FastAPI, path: str) -> _Exchange:
    exchange = _Exchange()
    await _run(app, path, exchange, anyio.Event())
    return exchange


@pytest.mark.parametrize("stream_path", [_STREAM_PATH, "/ui-api/v1/events/stream"])
async def test_open_streams_use_the_stream_budget_and_leave_work_admissible(
    tmp_path: Path,
    stream_path: str,
) -> None:
    assert _DASHBOARD.stream_limit > _DASHBOARD.concurrency_limit
    app = create_test_http_app(tmp_path / "instance")
    disconnect = anyio.Event()

    async with app.router.lifespan_context(app):
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as task_group:
                try:
                    # As many open streams as the plane has WORK slots: were a
                    # stream admitted as WORK, these alone would exhaust it.
                    streams = [
                        await _open_stream(task_group, app, disconnect, stream_path)
                        for _ in range(_DASHBOARD.concurrency_limit)
                    ]
                    assert [stream.status for stream in streams] == [200] * len(streams)

                    ordinary = await _request(app, _ORDINARY_PATH)
                    assert ordinary.status == 200

                    streams.extend(
                        [
                            await _open_stream(task_group, app, disconnect, stream_path)
                            for _ in range(
                                _DASHBOARD.stream_limit - _DASHBOARD.concurrency_limit
                            )
                        ]
                    )
                    assert [stream.status for stream in streams] == [200] * (
                        _DASHBOARD.stream_limit
                    )

                    refused = await _request(app, stream_path)
                    still_ordinary = await _request(app, _ORDINARY_PATH)
                finally:
                    disconnect.set()

            reconnected_disconnect = anyio.Event()
            async with anyio.create_task_group() as task_group:
                try:
                    reconnected = await _open_stream(
                        task_group, app, reconnected_disconnect, stream_path
                    )
                    assert reconnected.status == 200
                finally:
                    reconnected_disconnect.set()

    assert still_ordinary.status == 200
    assert refused.status == 503
    detail = RemoteProblemEnvelope.model_validate(
        json.loads(bytes(refused.body))
    ).detail.detail
    assert isinstance(detail, PlaneSaturationDetail)
    assert detail.plane == HttpPlane.DASHBOARD.value
    assert detail.budget is RemoteProblemBudget.STREAM
    assert detail.limit == _DASHBOARD.stream_limit
