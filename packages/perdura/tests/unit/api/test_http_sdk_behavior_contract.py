"""Behavior contracts shared by raw Public HTTP and the remote SDK.

These tests intentionally observe only the wire protocol (request identity,
idempotency, typed failures, and stream lifecycle).  They do not assert route
module ownership or transport implementation details.
"""

from __future__ import annotations

import json

import httpx
import pytest
from perdura.sdk import (
    Client,
    ClientCallOptions,
    ContextCreated,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageLogCursor,
    RequestId,
)
from perdura.sdk._generated.models import ApplicationProblemDetail
from perdura.sdk.errors import (
    ProtocolTransportFailure,
    RemoteProblem,
    RemoteProblemKind,
)
from returns.result import Failure, Success


def _context_request() -> ContextCreateRequest:
    return ContextCreateRequest(
        instructions="wire parity",
        spec=ContextCreateSpec(
            model_id="test-model",
            mcp_servers=[],
            # A permission-rule draft is not a creation field. A stored rule does not grant or deny.
        ),
    )


def _created() -> ContextCreated:
    return ContextCreated(
        context_id="ctx-1", channel_id="channel-1", message_cursor="message-cursor"
    )


@pytest.mark.asyncio
async def test_raw_public_http_and_sdk_preserve_request_identity_and_wire_shape() -> (
    None
):
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_created().model_dump(mode="json"))

    call_options = ClientCallOptions(
        request_id=RequestId("parity-request"),
        idempotency_key=IdempotencyKey("parity-operation"),
    )
    body = _context_request().model_dump(mode="json")
    async with httpx.AsyncClient(
        base_url="http://public.example",
        transport=httpx.MockTransport(handler),
    ) as raw:
        raw_response = await raw.post(
            "/api/v1/contexts",
            json=body,
            headers={
                "X-Request-ID": str(call_options.request_id),
                "Idempotency-Key": str(call_options.idempotency_key),
            },
        )
    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        sdk_result = await client.with_call_options(call_options).contexts.create(
            _context_request(),
            idempotency_key=call_options.idempotency_key,
        )

    assert raw_response.status_code == 200
    assert sdk_result == Success(_created())
    assert len(requests) == 2
    assert [(request.method, request.url.path) for request in requests] == [
        ("POST", "/api/v1/contexts"),
        ("POST", "/api/v1/contexts"),
    ]
    assert all(
        request.headers["X-Request-ID"] == "parity-request" for request in requests
    )
    assert all(
        request.headers["Idempotency-Key"] == "parity-operation" for request in requests
    )
    assert [json.loads(request.content) for request in requests] == [body, body]


@pytest.mark.asyncio
async def test_sdk_maps_malformed_success_to_typed_protocol_failure_with_request_id() -> (
    None
):
    async def malformed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"not": "a ContextCreated"})

    call_options = ClientCallOptions(request_id=RequestId("protocol-request"))
    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(malformed),
    ) as client:
        result = await client.with_call_options(call_options).contexts.create(
            _context_request(),
            idempotency_key=IdempotencyKey("protocol-operation"),
        )

    assert isinstance(result, Failure)
    failure = result.failure()
    assert isinstance(failure, ProtocolTransportFailure)
    assert failure.request_id == "protocol-request"
    assert failure.status_code == 200


@pytest.mark.asyncio
async def test_same_idempotency_key_is_forwarded_on_repeated_mutations() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=_created().model_dump(mode="json"),
        )

    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        request = _context_request()
        first = await client.contexts.create(
            request, idempotency_key=IdempotencyKey("job-key")
        )
        second = await client.contexts.create(
            request, idempotency_key=IdempotencyKey("job-key")
        )

    assert first == second == Success(_created())
    assert len(requests) == 2
    assert [request.headers["Idempotency-Key"] for request in requests] == [
        "job-key",
        "job-key",
    ]
    assert [request.headers["X-Request-ID"] for request in requests]
    assert len({request.headers["X-Request-ID"] for request in requests}) == 2


@pytest.mark.asyncio
async def test_remote_problem_keeps_typed_kind_and_server_request_id() -> None:
    async def forbidden(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "detail": {
                    "code": "forbidden",
                    "message": "not allowed",
                    "detail": {"resource": "job-1"},
                    "request_id": "server-request",
                }
            },
        )

    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(forbidden),
    ) as client:
        result = await client.channels.list_channels(ContextId("ctx-1"))

    assert isinstance(result, Failure)
    failure = result.failure()
    assert isinstance(failure, RemoteProblem)
    assert failure.code is RemoteProblemKind.FORBIDDEN
    assert failure.request_id == "server-request"
    assert isinstance(failure.detail, ApplicationProblemDetail)
    assert failure.detail.model_extra == {"resource": "job-1"}


class _TrackingSSEStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.close_count = 0

    async def __aiter__(self):
        yield self.payload

    async def aclose(self) -> None:
        self.close_count += 1


@pytest.mark.asyncio
async def test_sdk_stream_close_releases_subscription_exactly_once() -> None:
    payload = (
        b"id: cursor-1\n"
        b"event: message\n"
        b'data: {"message_id":"message-1","channel":"channel-1",'
        b'"meta":{"name":"communication.message_posted",'
        b'"origin":null,'
        b'"sender_endpoint_id":"task-1","sender_name":"Agent",'
        b'"sender_is_user":false,"sender_identity":{"endpoint_id":"task-1",'
        b'"endpoint_kind":"task","display_name":"Agent","avatar_label":"AG"}},'
        b'"data":{"kind":"text","text":"ready"},'
        b'"created_at":1.0}\n\n'
    )
    stream = _TrackingSSEStream(payload)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        )

    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        opened = await client.channels.open_stream(
            ContextId("ctx-1"),
            "channel-1",
            after_cursor=MessageLogCursor("cursor-0"),
        )
        iterator = opened.unwrap()
        event = await anext(iterator)
        await iterator.aclose()

    assert event.cursor == "cursor-1"
    assert stream.close_count == 1
