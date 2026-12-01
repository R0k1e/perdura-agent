"""One Dashboard response multiplexes canonical live resource subscriptions."""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from urllib.parse import parse_qs, unquote, urlsplit

import anyio
from anyio.streams.memory import MemoryObjectSendStream
from fastapi import APIRouter, HTTPException, Request
from fastapi.routing import APIRoute
from perdura.api.http.deps import ApplicationServicesDep
from perdura.api.http.response_docs import (
    APPLICATION_PROBLEM_RESPONSES,
    sse_response_documentation,
)
from perdura.api.http.streaming import (
    ServerSentEventResponse,
    event_stream_response,
    sse_event,
)
from perdura.contracts.dashboard.event_transport import (
    DashboardEventSubscription,
    DashboardEventSubscriptions,
    DashboardEventTransportFrame,
)
from pydantic import (
    RootModel,
    ValidationError,
)
from starlette.routing import Match
from starlette.types import Scope

from . import context_channels, plugins, projections, run_events

router = APIRouter(
    prefix="/ui-api/v1", tags=["events"], responses=APPLICATION_PROBLEM_RESPONSES
)


class _PathParameters(RootModel[dict[str, str]]):
    pass


def _resource_route(url: str) -> tuple[APIRoute, dict[str, str]]:
    path = unquote(urlsplit(url).path)
    scope: Scope = {"type": "http", "method": "GET", "path": path, "root_path": ""}
    for resource_router in (
        projections.router,
        context_channels.router,
        run_events.router,
        plugins.router,
    ):
        for route in resource_router.routes:
            if not isinstance(route, APIRoute):
                continue
            match, child = route.matches(scope)
            if match is Match.FULL:
                return route, _PathParameters.model_validate(child["path_params"]).root
    raise HTTPException(404, "Event resource not found")


async def _open_resource(
    request: Request,
    services: ApplicationServicesDep,
    subscription: DashboardEventSubscription,
    resumed: DashboardEventSubscription | None,
) -> ServerSentEventResponse:
    route, parameters = _resource_route(subscription.url)
    cursor = (
        subscription.after_cursor
        or parse_qs(urlsplit(subscription.url).query).get("after_cursor", [""])[0]
        or (
            resumed.after_cursor
            if resumed is not None and resumed.url == subscription.url
            else ""
        )
    )
    if route.endpoint is projections.events:
        return await projections.events(request, services, cursor)
    if route.endpoint is projections.context_events:
        return await projections.context_events(
            request, parameters["context_id"], services, cursor
        )
    if route.endpoint is context_channels.events:
        return await context_channels.events(
            request,
            parameters["context_id"],
            parameters["channel_id"],
            services,
            cursor,
        )
    if route.endpoint is run_events.events:
        return await run_events.events(
            request, parameters["context_id"], parameters["run_id"], services, cursor
        )
    if route.endpoint is plugins.plugin_im_session_events:
        return await plugins.plugin_im_session_events(
            parameters["name"], parameters["session_id"], request, services
        )
    raise HTTPException(400, "The resource is not an event subscription")


async def _transport(
    request: Request,
    services: ApplicationServicesDep,
    body: DashboardEventSubscriptions,
    resumed: DashboardEventSubscription | None,
) -> AsyncIterator[str]:
    send, receive = anyio.create_memory_object_stream[DashboardEventTransportFrame](16)

    async def forward(
        subscription: DashboardEventSubscription,
        output: MemoryObjectSendStream[DashboardEventTransportFrame],
    ) -> None:
        async with output:
            try:
                response = await _open_resource(
                    request, services, subscription, resumed
                )
            except HTTPException as error:
                await output.send(
                    DashboardEventTransportFrame(
                        url=subscription.url, status=error.status_code, ended=True
                    )
                )
                return
            stream = response.body_iterator
            if not isinstance(stream, AsyncGenerator):
                raise TypeError("An event resource must own an asynchronous generator")
            try:
                await output.send(DashboardEventTransportFrame(url=subscription.url))
                async for frame in stream:
                    text = (
                        frame
                        if isinstance(frame, str)
                        else bytes(frame).decode("utf-8")
                    )
                    await output.send(
                        DashboardEventTransportFrame(url=subscription.url, frame=text)
                    )
            finally:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()
            await output.send(
                DashboardEventTransportFrame(url=subscription.url, ended=True)
            )

    async with anyio.create_task_group() as tasks:
        async with send, receive:
            for subscription in body.subscriptions:
                tasks.start_soon(forward, subscription, send.clone())
            await send.aclose()
            async for frame in receive:
                yield sse_event("subscription", frame.model_dump(mode="json"))
        tasks.cancel_scope.cancel()


@router.post(
    "/events/stream",
    response_model=DashboardEventTransportFrame,
    response_class=ServerSentEventResponse,
    responses=sse_response_documentation("DashboardEventTransportFrame"),
    operation_id="dashboard_events.stream",
)
async def stream(
    request: Request,
    body: DashboardEventSubscriptions,
    services: ApplicationServicesDep,
):
    last_event_id = request.headers.get("Last-Event-ID")
    try:
        resumed = (
            None
            if last_event_id is None
            else DashboardEventSubscription.model_validate_json(last_event_id)
        )
    except ValidationError as error:
        raise HTTPException(
            400, "Invalid Last-Event-ID subscription position"
        ) from error
    return event_stream_response(_transport(request, services, body, resumed))
