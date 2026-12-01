"""Generated Remote SDK protocol pins against MockTransport.

Channel-history query identity, mutation idempotency receipts, malformed
envelopes, timeout/unavailable/protocol failures, and the generated client
staying on `/api/v1/` are transport-protocol contracts. They start no Host.
"""

from __future__ import annotations

import httpx
import pytest
from helpers.http_sdk_lane_app import (
    BASE_URL,
)
from perdura.sdk import (
    ChannelId,
    Client,
    ClientCallOptions,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    FilesystemRoot,
    FileUploadRequest,
    IdempotencyKey,
    MessageLogCursor,
    MessageRequest,
    PublicContextControlRequest,
    RequestId,
)
from perdura.sdk.errors import (
    ProtocolTransportFailure,
    TimeoutTransportFailure,
    UnavailableTransportFailure,
)
from returns.result import Failure, Success

_PAGE = {
    "messages": [],
    "has_more": False,
    "next_cursor": None,
    "stream_cursor": "ml1.MA",
}


@pytest.mark.asyncio
async def test_sdk_rotates_the_operator_credential_without_returning_it() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(204)

    async with Client.connect(
        BASE_URL, token="operator-credential", transport=httpx.MockTransport(respond)
    ) as client:
        result = await client.rotate_api_token(idempotency_key=IdempotencyKey("rotate"))

    assert result == Success(None)
    (request,) = requests
    assert request.method == "POST"
    assert request.url.path == "/api/v1/auth/token:rotate"
    assert request.headers["Authorization"] == "Bearer operator-credential"
    assert request.headers["Idempotency-Key"] == "rotate"
    assert request.content == b""


@pytest.mark.asyncio
async def test_sdk_uses_explicit_bearer_for_json_upload_download_and_stream() -> None:
    requests: list[httpx.Request] = []
    token = "synthetic-instance-token"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/events"):
            return httpx.Response(
                200, content=b"", headers={"content-type": "text/event-stream"}
            )
        if request.url.path.endswith("/content"):
            return httpx.Response(200, content=b"file")
        if request.url.path.endswith("/upload"):
            return httpx.Response(
                200, json={"resource_id": "resource", "filename": "a.txt"}
            )
        return httpx.Response(200, json={"channels": []})

    async with Client.connect(
        BASE_URL, token=token, transport=httpx.MockTransport(respond)
    ) as client:
        context = ContextId("token-context")
        await client.channels.list_channels(context)
        await client.files.upload(
            FileUploadRequest(
                filename="a.txt", content=b"file", media_type="text/plain"
            ),
            idempotency_key=IdempotencyKey("token-upload"),
        )
        await client.files.read_file(context, FilesystemRoot.WORKSPACE, "a.txt")
        stream = await client.channels.open_stream(context, ChannelId("channel"))
        async for _event in stream.unwrap():
            pass

    assert len(requests) == 4
    assert {request.headers["Authorization"] for request in requests} == {
        f"Bearer {token}"
    }
    assert all(token not in str(request.url) for request in requests)


@pytest.mark.asyncio
async def test_http_and_sdk_channel_history_share_query_and_request_identity() -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_PAGE)

    options = ClientCallOptions(request_id=RequestId("history-request"))
    async with httpx.AsyncClient(
        base_url="http://public.example",
        transport=httpx.MockTransport(handler),
    ) as raw:
        raw_response = await raw.get(
            "/api/v1/contexts/ctx-1/channels/channel-1/messages",
            params={
                "limit": 3,
                "cursor": "cursor-1",
                "sender": "task:task-1",
                "kind": "text",
            },
            headers={"X-Request-ID": str(options.request_id)},
        )
    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        sdk_result = await client.with_call_options(options).channels.list_messages(
            ContextId("ctx-1"),
            ChannelId("channel-1"),
            limit=3,
            cursor="cursor-1",
            sender="task:task-1",
            kind="text",
        )

    assert raw_response.status_code == 200
    assert isinstance(sdk_result, Success)
    assert sdk_result.unwrap().model_dump(mode="json") == _PAGE
    assert len(requests) == 2
    assert requests[0].method == requests[1].method == "GET"
    assert (
        requests[0].url.path
        == requests[1].url.path
        == ("/api/v1/contexts/ctx-1/channels/channel-1/messages")
    )
    assert dict(requests[0].url.params) == dict(requests[1].url.params)
    assert requests[0].headers["X-Request-ID"] == "history-request"
    assert requests[1].headers["X-Request-ID"] == "history-request"


@pytest.mark.asyncio
async def test_sdk_channel_mutation_keeps_idempotency_and_returns_typed_receipt() -> (
    None
):
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"message_id": "message-1"})

    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        first = await client.channels.send_message(
            ContextId("ctx-1"),
            ChannelId("channel-1"),
            MessageRequest(message="hello"),
            idempotency_key=IdempotencyKey("message-key"),
        )
        second = await client.channels.send_message(
            ContextId("ctx-1"),
            ChannelId("channel-1"),
            MessageRequest(message="hello"),
            idempotency_key=IdempotencyKey("message-key"),
        )

    assert isinstance(first, Success)
    assert isinstance(second, Success)
    assert first.unwrap().message_id == second.unwrap().message_id == "message-1"
    assert [request.url.path for request in requests] == [
        "/api/v1/contexts/ctx-1/channels/channel-1/messages",
        "/api/v1/contexts/ctx-1/channels/channel-1/messages",
    ]
    assert [request.headers["Idempotency-Key"] for request in requests] == [
        "message-key",
        "message-key",
    ]
    assert len({request.headers["X-Request-ID"] for request in requests}) == 2


@pytest.mark.asyncio
async def test_sdk_malformed_error_envelope_is_a_typed_protocol_failure() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"unexpected": "shape"})

    options = ClientCallOptions(request_id=RequestId("error-request"))
    async with Client.connect(
        "http://public.example",
        transport=httpx.MockTransport(handler),
    ) as client:
        result = await client.with_call_options(options).channels.list_messages(
            ContextId("ctx-1"),
            ChannelId("channel-1"),
            limit=2,
            cursor=MessageLogCursor("cursor-1"),
        )

    assert isinstance(result, Failure)
    failure = result.failure()
    assert isinstance(failure, ProtocolTransportFailure)
    assert failure.request_id == "error-request"
    assert failure.status_code == 503


@pytest.mark.asyncio
async def test_transport_timeout_unavailable_and_protocol_errors_stay_typed() -> None:
    def timing_out(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated read timeout")

    def unavailable(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("simulated connect failure")

    def malformed(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    options = ClientCallOptions(request_id=RequestId("transport-typed"))
    results = []
    for handler in (timing_out, unavailable, malformed):
        async with Client.connect(
            BASE_URL, transport=httpx.MockTransport(handler)
        ) as client:
            results.append(
                await client.with_call_options(options).channels.list_channels(
                    ContextId("transport-context")
                )
            )

    assert all(isinstance(result, Failure) for result in results)
    failures = [result.failure() for result in results]
    assert isinstance(failures[0], TimeoutTransportFailure)
    assert isinstance(failures[1], UnavailableTransportFailure)
    assert isinstance(failures[2], ProtocolTransportFailure)
    assert {failure.request_id for failure in failures} == {"transport-typed"}


@pytest.mark.asyncio
async def test_no_generated_sdk_capability_leaves_the_public_api_plane() -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={})

    async with Client.connect(
        BASE_URL, transport=httpx.MockTransport(respond)
    ) as client:
        ctx, channel = ContextId("plane-context"), ChannelId("plane-channel")
        await client.channels.list_channels(ctx)
        await client.channels.list_messages(ctx, channel, limit=1)
        await client.channels.send_message(
            ctx,
            channel,
            MessageRequest(message="plane"),
            idempotency_key=IdempotencyKey("plane-send"),
        )
        await client.events.list_events(ctx)
        await client.files.list_files(ctx, FilesystemRoot.AGENT)
        await client.contexts.result(ctx)
        await client.contexts.create(
            ContextCreateRequest(
                goal="plane",
                spec=ContextCreateSpec(model_id="test-model", mcp_servers=[]),
            ),
            idempotency_key=IdempotencyKey("plane-create"),
        )
        await client.contexts.cancel(
            ctx,
            PublicContextControlRequest(expected_revision=0),
            idempotency_key=IdempotencyKey("plane-cancel"),
        )

    paths = [request.url.path for request in requests]

    assert len(paths) == 8
    assert all(path.startswith("/api/v1/") for path in paths)
    assert not any(
        path.startswith(("/ui-api/", "/ingress/", "/bridge/", "/dashboard/", "/health"))
        for path in paths
    )
