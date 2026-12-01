"""HTTP-owned server-sent event framing and setup streams."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, AsyncIterator

import anyio
from fastapi.responses import StreamingResponse
from perdura.contracts.dashboard.plugins import DashboardIMSetupSessionStatusView
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.types import Message, Receive, Scope, Send

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
_KEEPALIVE_PAYLOAD = ": keepalive\n\n"


class LiveStreamLifetime:
    """Stop in-flight HTTP responses before the Host drains connections."""

    def __init__(self) -> None:
        self.scopes: set[anyio.CancelScope] = set()
        self.stopping = False

    def close(self) -> None:
        self.stopping = True
        for scope in tuple(self.scopes):
            scope.cancel()


def live_stream_lifetime(app: Starlette) -> LiveStreamLifetime:
    lifetime = getattr(app.state, "live_stream_lifetime", None)
    if not isinstance(lifetime, LiveStreamLifetime):
        raise RuntimeError("The HTTP Host must own its live stream lifetime.")
    return lifetime


class ServerSentEventResponse(StreamingResponse):
    """Runtime SSE response with route-owned OpenAPI content metadata."""

    media_type = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        lifetime = live_stream_lifetime(scope["app"])
        if lifetime.stopping:
            await Response(status_code=503)(scope, receive, send)
            return
        started = False
        finished = False

        async def track_send(message: Message) -> None:
            nonlocal started, finished
            await send(message)
            if message["type"] == "http.response.start":
                started = True
            elif message["type"] == "http.response.body" and not message.get(
                "more_body", False
            ):
                finished = True

        try:
            with anyio.CancelScope() as stream_scope:
                lifetime.scopes.add(stream_scope)
                try:
                    await super().__call__(scope, receive, track_send)
                finally:
                    lifetime.scopes.discard(stream_scope)
                    with anyio.CancelScope(shield=True):
                        if isinstance(self.body_iterator, AsyncGenerator):
                            await self.body_iterator.aclose()
            if stream_scope.cancel_called and not started:
                with anyio.CancelScope(shield=True):
                    await Response(status_code=503)(scope, receive, send)
        finally:
            if lifetime.stopping and started and not finished:
                with anyio.CancelScope(shield=True):
                    await send(
                        {
                            "type": "http.response.body",
                            "body": b"",
                            "more_body": False,
                        }
                    )


def keepalive_payload() -> str:
    return _KEEPALIVE_PAYLOAD


def sse_event(
    event_name: str,
    payload: object,
    *,
    event_id: str | None = None,
) -> str:
    id_line = "" if event_id is None else f"id: {event_id}\n"
    return f"event: {event_name}\n{id_line}data: {json.dumps(payload)}\n\n"


def event_stream_response(stream: AsyncIterator[str]) -> ServerSentEventResponse:
    return ServerSentEventResponse(
        stream,
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


async def _serialize_json_stream(
    payloads: AsyncIterator[DashboardIMSetupSessionStatusView],
) -> AsyncIterator[str]:
    async for payload in payloads:
        yield f"data: {json.dumps(payload.model_dump(mode='json'))}\n\n"


def iter_gateway_session_events(
    payloads: AsyncIterator[DashboardIMSetupSessionStatusView],
) -> AsyncIterator[str]:
    return _serialize_json_stream(payloads)


__all__ = [
    "SSE_HEADERS",
    "LiveStreamLifetime",
    "ServerSentEventResponse",
    "event_stream_response",
    "iter_gateway_session_events",
    "keepalive_payload",
    "live_stream_lifetime",
    "sse_event",
]
