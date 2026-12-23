"""A Context channel remains available after one Run completes."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from dataclasses import dataclass, field

import anyio
import httpx
import pytest
from fastapi import FastAPI
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_app import create_test_http_app, http_app_token
from helpers.queued_inference import code_tool_turn, scripted_inference
from perdura.abi.execution.run_phase import RunPhase
from perdura.kernel.communication.context_opening import operator_channel_id
from perdura.kernel.context.code_run_state import CodeRunOutcome
from perdura.kernel.context.inference_reading import inference_read_facts
from perdura.primitive.identities import ContextId as PrimitiveContextId
from perdura.sdk import (
    ChannelId,
    Client,
    ContextCreateRequest,
    ContextCreateSpec,
    ContextId,
    IdempotencyKey,
    MessageRequest,
    PublicContextControlRequest,
)
from returns.result import Success
from starlette.types import Message, Scope

_WAIT_FOR_CONTROL = code_tool_turn(
    "Wait for the operator to cancel this code.",
    "import asyncio\n"
    "await me.dashboard.send('Code waiting for control.')\n"
    "await asyncio.Event().wait()",
    background=True,
    notify="never",
)


async def _await_stage[T](
    stage: str, timeout_seconds: float, awaitable: Awaitable[T]
) -> T:
    try:
        with anyio.fail_after(timeout_seconds):
            return await awaitable
    except TimeoutError as error:
        raise AssertionError(
            f"stage={stage} timed out after {timeout_seconds:g}s"
        ) from error


@dataclass
class _ChannelStreamExchange:
    started: asyncio.Event = field(default_factory=asyncio.Event)
    status_code: int | None = None
    chunks: asyncio.Queue[bytes] = field(default_factory=asyncio.Queue)


async def _serve_channel_stream(
    app: FastAPI,
    context_id: str,
    channel_id: ChannelId,
    exchange: _ChannelStreamExchange,
    disconnect: asyncio.Event,
) -> None:
    path = f"/api/v1/contexts/{context_id}/channels/{channel_id}/events"
    scope: Scope = {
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
            (b"x-request-id", b"channel-stream"),
            (b"authorization", f"Bearer {http_app_token(app)}".encode("ascii")),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("perdura.test", 80),
    }
    request_sent = False

    async def receive() -> Message:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            exchange.status_code = message["status"]
            exchange.started.set()
        elif message["type"] == "http.response.body":
            body = message.get("body", b"")
            if body:
                await exchange.chunks.put(bytes(body))

    await app(scope, receive, send)


@pytest.mark.anyio
async def test_context_channel_stream_survives_code_completion(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("PERDURA_EXPERIMENTAL_ASYNC_RUNTIME", "1")
    store_root = tmp_path / "context-channel-stream"
    async with scripted_inference(
        store_root,
        monkeypatch,
        (_WAIT_FOR_CONTROL, "Waiting for control.", "Received."),
    ):
        app = create_test_http_app(store_root)
        async with app.router.lifespan_context(app):
            state = host_server_state(app)
            transport = httpx.ASGITransport(app=app)
            async with Client.connect(
                "http://perdura.test",
                transport=transport,
                token=http_app_token(app),
            ) as client:
                started = await client.contexts.create(
                    ContextCreateRequest(
                        instructions="wait for cancellation while the Context channel stays open",
                        spec=ContextCreateSpec(
                            model_id="fake-model",
                            mcp_servers=(),
                        ),
                    ),
                    idempotency_key=IdempotencyKey("run:channel-stream-lifetime"),
                )
                assert isinstance(started, Success), started
                run = started.unwrap()
                context_id = ContextId(run.context_id)
                channel_id = ChannelId(
                    str(operator_channel_id(PrimitiveContextId(run.context_id)))
                )

                waiting = await _await_stage(
                    "wait_for_live_code",
                    30.0,
                    wait_for_context_state(
                        state,
                        context_id=run.context_id,
                        predicate=lambda snapshot: bool(snapshot.code_runs.running)
                        and bool(inference_read_facts(snapshot))
                        and inference_read_facts(snapshot)[-1].phase
                        is RunPhase.SUCCEEDED
                        and any(
                            getattr(message.content, "text", None)
                            == "Code waiting for control."
                            for message in snapshot.communication.all_messages()
                        ),
                        what="native code waiting for Context control",
                    ),
                )
                (claim,) = waiting.code_runs.running
                exchange = _ChannelStreamExchange()
                disconnect = asyncio.Event()
                stream_task = asyncio.create_task(
                    _serve_channel_stream(
                        app,
                        run.context_id,
                        channel_id,
                        exchange,
                        disconnect,
                    )
                )
                try:
                    await _await_stage(
                        "open_context_channel_stream",
                        10.0,
                        exchange.started.wait(),
                    )
                    assert exchange.status_code == 200
                    scheduling = await client.contexts.state(context_id)
                    assert isinstance(scheduling, Success), scheduling
                    cancelled = await _await_stage(
                        "cancel_run",
                        15.0,
                        client.contexts.cancel(
                            context_id,
                            PublicContextControlRequest(
                                expected_revision=scheduling.unwrap().control_revision
                            ),
                            idempotency_key=IdempotencyKey("run:channel-stream-cancel"),
                        ),
                    )
                    assert isinstance(cancelled, Success), cancelled
                    settled = await _await_stage(
                        "wait_for_code_completion",
                        30.0,
                        wait_for_context_state(
                            state,
                            context_id=run.context_id,
                            predicate=lambda snapshot: bool(snapshot.code_runs.settled),
                            what="the cancelled native CodeRun to settle",
                        ),
                    )
                    (completion,) = settled.code_runs.settled
                    assert completion.claim == claim
                    assert completion.outcome is CodeRunOutcome.CANCELLED

                    posted = await _await_stage(
                        "send_context_channel_message",
                        10.0,
                        client.channels.send_message(
                            context_id,
                            channel_id,
                            MessageRequest(
                                message="The Context channel is still open."
                            ),
                            idempotency_key=IdempotencyKey("channel:after-run-cancel"),
                        ),
                    )
                    assert isinstance(posted, Success), posted

                    async def receive_posted_event() -> bytes:
                        received = bytearray()
                        expected = str(posted.unwrap().message_id).encode()
                        while True:
                            received.extend(await exchange.chunks.get())
                            if expected in received:
                                return bytes(received)

                    streamed = await _await_stage(
                        "read_matching_channel_event",
                        10.0,
                        receive_posted_event(),
                    )
                finally:
                    disconnect.set()
                    await _await_stage("close_channel_stream", 5.0, stream_task)

    assert str(posted.unwrap().message_id).encode() in streamed


pytestmark = pytest.mark.contract_family("runtime.messaging")
