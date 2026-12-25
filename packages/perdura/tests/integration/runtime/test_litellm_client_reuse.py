"""Public integration regressions for LiteLLM connection reuse and deadlines."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import socket
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from helpers.conversation_runs import converse, personal_context_id
from helpers.host_context_observation import wait_for_context_state
from helpers.host_state import host_server_state
from helpers.http_sdk_lane_app import open_lane_host
from helpers.queued_inference import (
    SCRIPTED_PROVIDER_API_KEY,
    ScriptedModel,
    write_scripted_models,
)
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
)
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.context.code_run_state import InferencePhase
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.service import LiteLLMService
from returns.result import Result

pytestmark = pytest.mark.contract_family("runtime.provider")

_MODEL_ID = "model"


class _KeepAliveServer:
    """Minimal asyncio HTTP/1.1 keep-alive mock for Chat, Responses, and Anthropic."""

    def __init__(self) -> None:
        self.accepted_connections = 0
        self.active_connections = 0
        self.requests: list[dict[str, Any]] = []
        self.hang_headers_seconds = 0.0
        self.stream_chunk_delay_seconds = 0.0
        self.stream_chunk_count = 1
        self.drop_next_before_response = False
        self._writers: set[asyncio.StreamWriter] = set()
        self._server: asyncio.Server | None = None
        self.port = 0

    @property
    def openai_base(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    @property
    def anthropic_base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle_client, "127.0.0.1", 0)
        sock = self._server.sockets[0]
        self.port = int(sock.getsockname()[1])

    async def close_idle_connections(self) -> None:
        for writer in tuple(self._writers):
            writer.close()
        await asyncio.sleep(0.05)

    async def stop(self) -> None:
        for writer in tuple(self._writers):
            writer.close()
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        self.accepted_connections += 1
        self.active_connections += 1
        self._writers.add(writer)
        try:
            while True:
                request_line = await reader.readline()
                if not request_line:
                    return
                parts = request_line.decode("latin1").strip().split(" ")
                if len(parts) < 2:
                    return
                path = parts[1]
                headers: dict[str, str] = {}
                while True:
                    line = await reader.readline()
                    if not line or line in (b"\r\n", b"\n"):
                        break
                    name, _, value = line.decode("latin1").partition(":")
                    headers[name.strip().lower()] = value.strip()
                length = int(headers.get("content-length", "0"))
                raw_body = await reader.readexactly(length) if length else b""
                payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                self.requests.append({"path": path, "headers": headers})

                if self.drop_next_before_response:
                    self.drop_next_before_response = False
                    return

                if self.hang_headers_seconds > 0:
                    await asyncio.sleep(self.hang_headers_seconds)

                is_stream = bool(payload.get("stream"))
                if "/messages" in path:
                    await self._write_anthropic(writer, is_stream=is_stream)
                elif "/responses" in path:
                    await self._write_responses(writer, is_stream=is_stream)
                else:
                    await self._write_openai(writer, is_stream=is_stream)
        except (
            asyncio.IncompleteReadError,
            ConnectionResetError,
            BrokenPipeError,
            OSError,
            asyncio.CancelledError,
        ):
            return
        finally:
            self._writers.discard(writer)
            self.active_connections = max(0, self.active_connections - 1)
            if not writer.is_closing():
                writer.close()

    async def _write_json(
        self, writer: asyncio.StreamWriter, body_obj: dict[str, Any]
    ) -> None:
        raw = json.dumps(body_obj).encode("utf-8")
        writer.write(
            (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(raw)}\r\n"
                "Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
            + raw
        )
        await writer.drain()

    async def _write_sse(
        self, writer: asyncio.StreamWriter, chunks: list[bytes]
    ) -> None:
        total = sum(len(chunk) for chunk in chunks)
        writer.write(
            (
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/event-stream\r\n"
                f"Content-Length: {total}\r\n"
                "Connection: keep-alive\r\n\r\n"
            ).encode("ascii")
        )
        await writer.drain()
        for chunk in chunks:
            if self.stream_chunk_delay_seconds > 0:
                await asyncio.sleep(self.stream_chunk_delay_seconds)
            writer.write(chunk)
            await writer.drain()

    async def _write_openai(
        self, writer: asyncio.StreamWriter, *, is_stream: bool
    ) -> None:
        if not is_stream:
            await self._write_json(
                writer,
                {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": 5,
                        "completion_tokens": 2,
                        "total_tokens": 7,
                    },
                },
            )
            return
        chunks = [
            (
                f'data: {{"id":"chatcmpl-1","object":"chat.completion.chunk",'
                f'"created":1,"model":"gpt-4o-mini","choices":[{{"index":0,'
                f'"delta":{{"content":"{"ok" if idx == 0 else "."}"}},'
                f'"finish_reason":null}}]}}\n\n'
            ).encode()
            for idx in range(self.stream_chunk_count)
        ]
        chunks.append(
            b'data: {"id":"chatcmpl-1","object":"chat.completion.chunk",'
            b'"created":1,"model":"gpt-4o-mini","choices":[{"index":0,'
            b'"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":5,'
            b'"completion_tokens":2,"total_tokens":7}}\n\n'
        )
        chunks.append(b"data: [DONE]\n\n")
        await self._write_sse(writer, chunks)

    async def _write_responses(
        self, writer: asyncio.StreamWriter, *, is_stream: bool
    ) -> None:
        if not is_stream:
            await self._write_json(
                writer,
                {
                    "id": "resp_1",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": "gpt-4o-mini",
                    "output": [
                        {
                            "id": "msg_1",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": "ok",
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
                },
            )
            return
        await self._write_sse(
            writer,
            [
                b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"ok"}\n\n',
                b'event: response.completed\ndata: {"type":"response.completed","response":{"id":"resp_1","object":"response","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":5,"output_tokens":2,"total_tokens":7}}}\n\n',
            ],
        )

    async def _write_anthropic(
        self, writer: asyncio.StreamWriter, *, is_stream: bool
    ) -> None:
        if not is_stream:
            await self._write_json(
                writer,
                {
                    "id": "msg_1",
                    "type": "message",
                    "role": "assistant",
                    "model": "claude-3-5-sonnet-20241022",
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 5, "output_tokens": 2},
                },
            )
            return
        await self._write_sse(
            writer,
            [
                b'event: message_start\ndata: {"type":"message_start","message":{"id":"msg_1","type":"message","role":"assistant","content":[],"model":"claude-3-5-sonnet-20241022","stop_reason":null,"usage":{"input_tokens":5,"output_tokens":1}}}\n\n',
                b'event: content_block_start\ndata: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}\n\n',
                b'event: content_block_delta\ndata: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}\n\n',
                b'event: content_block_stop\ndata: {"type":"content_block_stop","index":0}\n\n',
                b'event: message_delta\ndata: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":2}}\n\n',
                b'event: message_stop\ndata: {"type":"message_stop"}\n\n',
            ],
        )


@asynccontextmanager
async def _local_server() -> AsyncIterator[_KeepAliveServer]:
    server = _KeepAliveServer()
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


def _service(
    *,
    provider: str,
    api_base: str,
    api_key: str = "test-key",  # pragma: allowlist secret
    stream: bool = True,
    model_name: str = "gpt-4o-mini",
) -> LiteLLMService:
    return LiteLLMService(
        ProviderInferenceConfig(
            default_model_id=_MODEL_ID,
            seed=1,
            models={
                _MODEL_ID: ProviderModelConfig(
                    model_name=model_name,
                    provider=provider,
                    api_base=api_base,
                    api_key=api_key,
                    stream=stream,
                )
            },
        ),
        _MODEL_ID,
    )


async def _call(
    service: LiteLLMService,
    *,
    deadline_seconds: float = 30.0,
    idle_seconds: float = 10.0,
) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        [{"role": "user", "content": "hello"}],
        model_name=_MODEL_ID,
        deadline=create_local_deadline(deadline_seconds),
        stream_idle_timeout_seconds=idle_seconds,
    )


@pytest.mark.parametrize(
    ("provider", "model_name", "stream"),
    [
        ("openai", "gpt-4o-mini", False),
        ("openai", "gpt-4o-mini", True),
        ("responses", "gpt-4o-mini", False),
        ("responses", "gpt-4o-mini", True),
        ("anthropic", "claude-3-5-sonnet-20241022", False),
        ("anthropic", "claude-3-5-sonnet-20241022", True),
    ],
)
async def test_twenty_sequential_calls_reuse_one_connection(
    provider: str, model_name: str, stream: bool
) -> None:
    async with _local_server() as server:
        api_base = (
            server.anthropic_base if provider == "anthropic" else server.openai_base
        )
        service = _service(
            provider=provider,
            api_base=api_base,
            api_key=f"seq-{provider}-{stream}",
            stream=stream,
            model_name=model_name,
        )
        for _ in range(20):
            assert (
                await _call(service, deadline_seconds=180.0)
            ).unwrap().content == "ok"
        assert len(server.requests) == 20
        assert server.accepted_connections == 1


@pytest.mark.parametrize("stream", [False, True])
async def test_four_concurrent_calls_reuse_pooled_connections(stream: bool) -> None:
    async with _local_server() as server:
        service = _service(
            provider="openai",
            api_base=server.openai_base,
            api_key=f"conc-{stream}",
            stream=stream,
        )
        results: list[str] = []

        async def run_one() -> None:
            results.append((await _call(service)).unwrap().content)

        async with anyio.create_task_group() as group:
            for _ in range(4):
                group.start_soon(run_one)
        assert results == ["ok"] * 4
        after_concurrent = server.accepted_connections
        assert 1 <= after_concurrent <= 4

        for _ in range(4):
            assert (await _call(service)).unwrap().content == "ok"
        assert server.accepted_connections == after_concurrent


@pytest.mark.parametrize("stream", [False, True])
async def test_deadline_expires_before_first_byte(stream: bool) -> None:
    async with _local_server() as server:
        server.hang_headers_seconds = 1.5
        service = _service(
            provider="openai",
            api_base=server.openai_base,
            api_key=f"hang-hdr-{stream}",
            stream=stream,
        )
        started = time.monotonic()
        # product-budget: prove LocalDeadline cuts a stalled upstream header wait promptly.
        result = await _call(service, deadline_seconds=0.25, idle_seconds=5.0)
        elapsed = time.monotonic() - started
        error = result.failure()
        assert error.category is ProviderErrorCategory.TRANSPORT
        assert error.code is ProviderErrorCode.TIMEOUT
        assert error.provider_called is True
        assert elapsed < 1.2


async def test_deadline_expires_mid_stream() -> None:
    async with _local_server() as server:
        server.stream_chunk_delay_seconds = 0.12
        server.stream_chunk_count = 10
        service = _service(
            provider="openai",
            api_base=server.openai_base,
            api_key="mid-stream",  # pragma: allowlist secret
            stream=True,
        )
        started = time.monotonic()
        # product-budget: prove LocalDeadline cuts a trickling stream even when idle_seconds is larger.
        result = await _call(service, deadline_seconds=0.30, idle_seconds=5.0)
        elapsed = time.monotonic() - started
        error = result.failure()
        assert error.category is ProviderErrorCategory.TRANSPORT
        assert error.code is ProviderErrorCode.TIMEOUT
        assert error.provider_called is True
        assert elapsed < 1.2


async def test_idle_stream_guardrail_fires_inside_deadline() -> None:
    async with _local_server() as server:
        server.stream_chunk_delay_seconds = 0.6
        server.stream_chunk_count = 3
        service = _service(
            provider="openai",
            api_base=server.openai_base,
            api_key="idle-stream",  # pragma: allowlist secret
            stream=True,
        )
        started = time.monotonic()
        # product-budget: prove stream_idle_timeout_seconds triggers idle guardrail before total deadline.
        result = await _call(service, deadline_seconds=5.0, idle_seconds=0.20)
        elapsed = time.monotonic() - started
        error = result.failure()
        assert error.category is ProviderErrorCategory.TRANSPORT
        assert error.code is ProviderErrorCode.TIMEOUT
        assert error.context["timeout_owner"] == "transport"
        assert error.context["transport_phase"] == "idle"
        assert elapsed < 1.2


async def test_deadline_expires_on_hanging_connect_handshake() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    port = listener.getsockname()[1]
    stop = threading.Event()
    held: list[socket.socket] = []

    def accept_forever() -> None:
        listener.settimeout(0.1)
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
                held.append(conn)
            except TimeoutError:
                continue
            except OSError:
                break

    thread = threading.Thread(target=accept_forever, daemon=True)
    thread.start()
    try:
        service = _service(
            provider="openai",
            api_base=f"https://127.0.0.1:{port}/v1",
            api_key="hang-tls",  # pragma: allowlist secret
            stream=False,
        )
        started = time.monotonic()
        # product-budget: prove LocalDeadline cuts a stalled TLS handshake cleanly.
        result = await _call(service, deadline_seconds=0.25, idle_seconds=5.0)
        elapsed = time.monotonic() - started
        error = result.failure()
        assert error.category is ProviderErrorCategory.TRANSPORT
        assert error.code is ProviderErrorCode.TIMEOUT
        assert error.provider_called is True
        assert elapsed < 1.2
    finally:
        stop.set()
        for conn in held:
            conn.close()
        listener.close()
        thread.join(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)


async def test_cancelled_stream_exits_promptly_and_keeps_client_reusable() -> None:
    async with _local_server() as server:
        server.stream_chunk_delay_seconds = 0.5
        server.stream_chunk_count = 5
        service = _service(
            provider="openai",
            api_base=server.openai_base,
            api_key="cancel-stream",  # pragma: allowlist secret
            stream=True,
        )
        started = time.monotonic()
        # product-budget: cancel mid-stream and confirm prompt cancellation without breaking reuse.
        with anyio.move_on_after(0.20):
            await _call(service, deadline_seconds=5.0, idle_seconds=5.0)
        assert time.monotonic() - started < 1.2

        server.stream_chunk_delay_seconds = 0.0
        server.stream_chunk_count = 1
        assert (await _call(service)).unwrap().content == "ok"


@pytest.mark.parametrize(
    ("provider", "model_name", "stream"),
    [
        ("openai", "gpt-4o-mini", True),
        ("responses", "gpt-4o-mini", True),
        ("anthropic", "claude-3-5-sonnet-20241022", True),
    ],
)
async def test_credentials_and_addresses_never_cross_between_calls(
    provider: str, model_name: str, stream: bool
) -> None:
    async with _local_server() as first, _local_server() as second:
        base1 = first.anthropic_base if provider == "anthropic" else first.openai_base
        base2 = second.anthropic_base if provider == "anthropic" else second.openai_base
        svc_a = _service(
            provider=provider,
            api_base=base1,
            api_key="key-alpha",  # pragma: allowlist secret
            stream=stream,
            model_name=model_name,
        )
        svc_b = _service(
            provider=provider,
            api_base=base1,
            api_key="key-beta",  # pragma: allowlist secret
            stream=stream,
            model_name=model_name,
        )
        svc_c = _service(
            provider=provider,
            api_base=base2,
            api_key="key-gamma",  # pragma: allowlist secret
            stream=stream,
            model_name=model_name,
        )
        assert (await _call(svc_a)).unwrap().content == "ok"
        assert (await _call(svc_b)).unwrap().content == "ok"
        assert (await _call(svc_c)).unwrap().content == "ok"

        header = "x-api-key" if provider == "anthropic" else "authorization"
        expected_a = "key-alpha" if provider == "anthropic" else "Bearer key-alpha"
        expected_b = "key-beta" if provider == "anthropic" else "Bearer key-beta"
        expected_c = "key-gamma" if provider == "anthropic" else "Bearer key-gamma"
        assert [req["headers"][header] for req in first.requests] == [
            expected_a,
            expected_b,
        ]
        assert [req["headers"][header] for req in second.requests] == [expected_c]


async def test_anthropic_streaming_succeeds_across_two_concurrent_event_loops() -> None:
    async with _local_server() as server:
        barrier = threading.Barrier(2)

        def run_loop(idx: int) -> list[str]:
            async def work() -> list[str]:
                service = _service(
                    provider="anthropic",
                    api_base=server.anthropic_base,
                    api_key=f"loop-key-{idx}",
                    stream=True,
                    model_name="claude-3-5-sonnet-20241022",
                )
                barrier.wait(timeout=RUNTIME_OBSERVATION_BUDGET_SECONDS)
                return [(await _call(service)).unwrap().content for _ in range(4)]

            return asyncio.run(work())

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            first_future = pool.submit(run_loop, 1)
            second_future = pool.submit(run_loop, 2)
            first_result = await anyio.to_thread.run_sync(first_future.result)
            second_result = await anyio.to_thread.run_sync(second_future.result)
        assert first_result == ["ok"] * 4
        assert second_result == ["ok"] * 4


@pytest.mark.parametrize(
    ("provider", "model_name", "stream"),
    [
        ("openai", "gpt-4o-mini", False),
        ("openai", "gpt-4o-mini", True),
        ("anthropic", "claude-3-5-sonnet-20241022", True),
    ],
)
async def test_idle_server_closed_connection_recovers_cleanly(
    provider: str, model_name: str, stream: bool
) -> None:
    async with _local_server() as server:
        api_base = (
            server.anthropic_base if provider == "anthropic" else server.openai_base
        )
        raw = _service(
            provider=provider,
            api_base=api_base,
            api_key=f"idle-close-{provider}-{stream}",
            stream=stream,
            model_name=model_name,
        )
        wrapped = RetryWrappedLLMService(
            raw,
            RetryConfig(
                max_attempts=2, wait_min=0.01, wait_max=0.02, wait_multiplier=0.01
            ),
        )
        assert (await _call(raw)).unwrap().content == "ok"

        # Quiet idle FIN: transport reconnects transparently without retry.
        await server.close_idle_connections()
        assert (await _call(raw)).unwrap().content == "ok"

        # Race drop before response: RetryWrappedLLMService retries TRANSPORT_FAILED.
        server.drop_next_before_response = True
        recovered = await wrapped.complete(
            [{"role": "user", "content": "hello"}],
            model_name=_MODEL_ID,
            deadline=create_local_deadline(5.0),
            stream_idle_timeout_seconds=2.0,
        )
        completion = recovered.unwrap()
        assert completion.content == "ok"
        assert len(completion.prior_attempts) == 1


async def test_real_host_reuses_connection_across_inference_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", SCRIPTED_PROVIDER_API_KEY)
    async with _local_server() as server:
        await write_scripted_models(
            tmp_path,
            server.port,
            (
                ScriptedModel(
                    model_id="default",
                    protocol="openai",
                    model_name="gpt-4o-mini",
                ),
            ),
        )
        async with open_lane_host(tmp_path) as host:
            context = await personal_context_id(host)
            for turn in range(3):
                await converse(host, context, f"turn {turn}")
                await wait_for_context_state(
                    host_server_state(host.app),
                    context_id=context,
                    predicate=lambda current, expected=turn + 1: (
                        sum(
                            1
                            for item in current.inferences
                            if item.lifecycle is not None
                            and item.lifecycle.phase is InferencePhase.SUCCEEDED
                        )
                        >= expected
                    ),
                    what=f"inference turn {turn} to end",
                )
            assert len(server.requests) >= 3
            assert server.accepted_connections == 1
