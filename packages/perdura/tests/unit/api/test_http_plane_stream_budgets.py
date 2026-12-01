from __future__ import annotations

import json
import re
from collections.abc import MutableMapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest
from fastapi import Request
from fastapi.routing import APIRoute
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.api.http.boundary import boundary_problem_response
from perdura.api.http.plane_policy import (
    HTTP_PLANE_POLICIES,
    HttpPlanePolicyMiddleware,
)
from perdura.api.http.router_catalog import (
    HttpPlane,
    is_streaming_route,
    streaming_routes_for_plane,
)
from perdura.api.http.streaming import LiveStreamLifetime
from perdura.app.application_boundary import (
    BoundaryProblem,
    UnavailableBoundaryError,
)
from perdura.contracts.public.problem import (
    PlaneSaturationDetail,
    RemoteProblemEnvelope,
)
from perdura.infra.persistence.security.api_token import InstanceApiToken
from starlette.applications import Starlette
from starlette.types import Message, Receive, Scope, Send


@pytest.fixture
def api_token(tmp_path: Path) -> InstanceApiToken:
    token = InstanceApiToken(tmp_path / "instance")
    token.ensure()
    return token


class _Authority:
    local_url = "http://testserver"

    def state(self) -> SimpleNamespace:
        return SimpleNamespace(remote_url=None)


class _ControlledApp:
    def __init__(self, plane: HttpPlane = HttpPlane.DASHBOARD) -> None:
        self.entries = 0
        self.entered = anyio.Event()
        self.release = anyio.Event()
        stream_route = next(iter(streaming_routes_for_plane(plane)))
        self.stream_method = next(iter(stream_route.methods))
        self.stream_path = re.sub(r"\{[^}]+\}", "value", stream_route.path)
        self.ordinary_path = (
            "/ui-api/v1/plugins/catalog"
            if plane is HttpPlane.DASHBOARD
            else "/api/v1/jobs/job/channels/list"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        del scope, receive
        self.entries += 1
        self.entered.set()
        await self.release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})


async def _ordinary_endpoint() -> dict[str, str]:
    return {"status": "ok"}


def _scope(path: str, *, token: str | None = None, method: str = "GET") -> Scope:
    headers = [(b"host", b"testserver"), (b"x-request-id", b"request-1")]
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    app = Starlette()
    app.state.live_stream_lifetime = LiveStreamLifetime()
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
        "state": {},
        "app": app,
    }


async def _receive() -> Message:
    return {"type": "http.request", "body": b"", "more_body": False}


async def _collect_response(
    middleware: HttpPlanePolicyMiddleware,
    path: str,
    token: str,
    method: str = "GET",
) -> list[Message]:
    messages: list[Message] = []

    async def send(message: Message) -> None:
        messages.append(message)

    await middleware(_scope(path, token=token, method=method), _receive, send)
    return messages


def _response_body(messages: list[Message]) -> dict[str, Any]:
    body = next(
        message["body"]
        for message in messages
        if message["type"] == "http.response.body"
    )
    return json.loads(body)


def _response_headers(messages: list[Message]) -> MutableMapping[str, str]:
    start = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    return {key.decode(): value.decode() for key, value in start["headers"]}


@pytest.mark.parametrize(
    ("plane", "readers", "streams_per_reader", "stream_limit"),
    [
        (HttpPlane.PUBLIC, 16, 64, 1024),
        (HttpPlane.DASHBOARD, 16, 4, 64),
        (HttpPlane.INGRESS, 0, 0, 0),
        (HttpPlane.BRIDGE, 0, 0, 0),
        (HttpPlane.HOST, 0, 0, 0),
    ],
)
def test_plane_policies_declare_bounded_work_and_stream_budgets(
    plane: HttpPlane,
    readers: int,
    streams_per_reader: int,
    stream_limit: int,
) -> None:
    policy = HTTP_PLANE_POLICIES[plane]

    assert policy.concurrency_limit > 0
    assert policy.stream_readers == readers
    assert policy.streams_per_reader == streams_per_reader
    assert policy.stream_limit == stream_limit


def test_streaming_classification_comes_from_declared_router_routes() -> None:
    streaming_route = next(iter(streaming_routes_for_plane(HttpPlane.DASHBOARD)))
    ordinary_route = APIRoute(
        "/ui-api/v1/plugins/catalog", _ordinary_endpoint, methods=["GET"]
    )

    assert is_streaming_route(streaming_route) is True
    assert is_streaming_route(ordinary_route) is False


@pytest.mark.asyncio
async def test_parked_stream_does_not_consume_dashboard_work_capacity(
    api_token: InstanceApiToken,
) -> None:
    plane = HttpPlane.DASHBOARD
    application = _ControlledApp(plane)
    middleware = HttpPlanePolicyMiddleware(
        application, _Authority(), api_token=api_token
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(
            _collect_response,
            middleware,
            application.stream_path,
            api_token.read(),
            application.stream_method,
        )
        await application.entered.wait()
        task_group.start_soon(
            _collect_response, middleware, application.ordinary_path, api_token.read()
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while application.entries < 2:
                await anyio.sleep(0)
        application.release.set()

    assert application.entries == 2


@pytest.mark.asyncio
async def test_stream_saturation_leaves_dashboard_work_requests_admissible(
    api_token: InstanceApiToken,
) -> None:
    plane = HttpPlane.DASHBOARD
    application = _ControlledApp(plane)
    middleware = HttpPlanePolicyMiddleware(
        application, _Authority(), api_token=api_token
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(
            _collect_response,
            middleware,
            application.stream_path,
            api_token.read(),
            application.stream_method,
        )
        await application.entered.wait()
        limit = HTTP_PLANE_POLICIES[plane].stream_limit
        for _ in range(limit - 1):
            task_group.start_soon(
                _collect_response,
                middleware,
                application.stream_path,
                api_token.read(),
                application.stream_method,
            )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while application.entries < limit:
                await anyio.sleep(0)
        refusal = await _collect_response(
            middleware,
            application.stream_path,
            api_token.read(),
            application.stream_method,
        )
        task_group.start_soon(
            _collect_response, middleware, application.ordinary_path, api_token.read()
        )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while application.entries < limit + 1:
                await anyio.sleep(0)
        application.release.set()

    assert _response_body(refusal)["detail"]["code"] == "unavailable"
    detail = RemoteProblemEnvelope.model_validate(_response_body(refusal)).detail.detail
    assert isinstance(detail, PlaneSaturationDetail)
    assert detail.budget == "stream"
    assert detail.limit == 64
    assert int(_response_headers(refusal)["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_public_stream_saturation_uses_the_1024_stream_budget(
    api_token: InstanceApiToken,
) -> None:
    plane = HttpPlane.PUBLIC
    application = _ControlledApp(plane)
    middleware = HttpPlanePolicyMiddleware(
        application, _Authority(), api_token=api_token
    )

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(
            _collect_response,
            middleware,
            application.stream_path,
            api_token.read(),
            application.stream_method,
        )
        await application.entered.wait()
        limit = HTTP_PLANE_POLICIES[plane].stream_limit
        for _ in range(limit - 1):
            task_group.start_soon(
                _collect_response,
                middleware,
                application.stream_path,
                api_token.read(),
                application.stream_method,
            )
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            while application.entries < limit:
                await anyio.sleep(0)
        refusal = await _collect_response(
            middleware,
            application.stream_path,
            api_token.read(),
            application.stream_method,
        )
        application.release.set()

    detail = RemoteProblemEnvelope.model_validate(_response_body(refusal)).detail.detail
    assert isinstance(detail, PlaneSaturationDetail)
    assert detail.plane == "public"
    assert detail.budget == "stream"
    assert detail.limit == 1024
    assert int(_response_headers(refusal)["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_application_unavailable_is_not_plane_saturation() -> None:
    scope = _scope("/ui-api/v1/plugins/catalog")
    request = Request(scope, receive=_receive)
    request.state.request_id = "request-1"
    response = boundary_problem_response(
        request,
        UnavailableBoundaryError(
            problem=BoundaryProblem(
                message="Job runtime is temporarily unavailable.",
                detail={"job_id": "job"},
            )
        ),
    )
    messages: list[Message] = []

    async def send(message: Message) -> None:
        messages.append(message)

    await response(scope, _receive, send)

    assert _response_body(messages)["detail"]["code"] == "unavailable"
    with pytest.raises(ValueError):
        PlaneSaturationDetail.model_validate(
            _response_body(messages)["detail"]["detail"]
        )
