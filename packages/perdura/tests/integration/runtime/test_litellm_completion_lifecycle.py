"""Public completion regressions for request ownership and accounting."""

from __future__ import annotations

import json
import threading
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING

import anyio
import httpx
import pytest
from helpers.mock_provider import ChatSdkStream
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from loguru import logger
from openai import AsyncOpenAI
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.provider import (
    LLMMessage,
    ModelCompletion,
    ProviderError,
    ProviderInferenceConfig,
    ProviderModelConfig,
    UsageMetrics,
)
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm import service as module
from perdura.plugins.builtin.litellm import stream_owner
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.primitive.idempotency import IdempotencyKey
from returns.result import Result

if TYPE_CHECKING:
    from litellm.exceptions import RateLimitError
else:
    RateLimitError = _litellm_bind("litellm.exceptions", "RateLimitError")

pytestmark = pytest.mark.contract_family("runtime.provider")


def _service(
    *,
    responses: bool = True,
    stream: bool = True,
    args: dict[str, object] | None = None,
) -> module.LiteLLMService:
    return module.LiteLLMService(
        ProviderInferenceConfig(
            default_model_id="model",
            seed=1,
            models={
                "model": ProviderModelConfig(
                    model_name="gpt-5-mini",
                    provider="responses" if responses else "openai",
                    stream=stream,
                    args=args or {},
                )
            },
        ),
        "model",
    )


async def _complete(
    service: module.LiteLLMService, **kwargs: object
) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        [{"role": "user", "content": "hello"}],
        model_name="model",
        deadline=create_local_deadline(5),
        stream_idle_timeout_seconds=1,
        request_kwargs=dict(kwargs),
    )


def _usage() -> SimpleNamespace:
    return SimpleNamespace(input_tokens=37, output_tokens=11, total_tokens=48)


@pytest.mark.parametrize("usage_only", [False, True])
@pytest.mark.parametrize("interrupted", [False, True])
@pytest.mark.parametrize(
    ("reported", "expected"),
    [
        (None, UsageMetrics()),
        (
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            UsageMetrics(input_tokens=0, output_tokens=0, total_tokens=0),
        ),
        (
            {"prompt_tokens": 10},
            UsageMetrics(input_tokens=10),
        ),
        (
            {
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
                "prompt_tokens_details": {"cached_tokens": 3, "cache_write_tokens": 2},
                "completion_tokens_details": {"reasoning_tokens": 4},
            },
            UsageMetrics(
                input_tokens=10,
                output_tokens=5,
                total_tokens=15,
                cached_input_tokens=3,
                cache_write_input_tokens=2,
                reasoning_tokens=4,
            ),
        ),
    ],
)
async def test_chat_sdk_records_only_provider_usage(
    monkeypatch: pytest.MonkeyPatch,
    usage_only: bool,
    interrupted: bool,
    reported: dict[str, object] | None,
    expected: UsageMetrics,
) -> None:
    def event(*, choices: list[object], **fields: object) -> dict[str, object]:
        return {
            "id": "chatcmpl-usage",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "gpt-5-mini",
            "choices": choices,
            **fields,
        }

    first = event(
        choices=[{"index": 0, "delta": {"role": "assistant", "content": "done"}}]
    )
    final = event(
        choices=[
            {
                "index": 0,
                "delta": {},
                "finish_reason": None if interrupted else "stop",
            }
        ]
    )
    events = [first, final]
    if reported is not None:
        if usage_only:
            events.append(event(choices=[], usage=reported))
        else:
            final["usage"] = reported
    wire = "".join(f"data: {json.dumps(item)}\n\n" for item in events).encode()

    class WireStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield wire
            if interrupted:
                raise httpx.ReadError("provider disconnected after reporting usage")
            yield b"data: [DONE]\n\n"

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            stream=WireStream(),
        )

    invoke_sdk = module.litellm.acompletion
    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as transport:
        async with AsyncOpenAI(
            api_key="local-test",  # pragma: allowlist secret
            http_client=transport,
        ) as client:

            async def invoke(**kwargs: object) -> object:
                return await invoke_sdk(**kwargs, client=client)

            monkeypatch.setattr(module.litellm, "acompletion", invoke)
            result = await _complete(_service(responses=False))

    if interrupted:
        actual = result.failure().usage
        if expected.measured is None:
            assert actual is None
            return
    else:
        actual = result.unwrap().usage
    assert actual is not None
    assert (
        actual.input_tokens,
        actual.output_tokens,
        actual.total_tokens,
        actual.cached_input_tokens,
        actual.cache_write_input_tokens,
        actual.reasoning_tokens,
    ) == (
        expected.input_tokens,
        expected.output_tokens,
        expected.total_tokens,
        expected.cached_input_tokens,
        expected.cache_write_input_tokens,
        expected.reasoning_tokens,
    )


class Stream(ChatSdkStream[object]):
    response: object = None

    def __init__(
        self, events: list[object], *, forbid_after_events: bool = False
    ) -> None:
        self.events = iter(events)
        self.forbid_after_events = forbid_after_events
        self.closed = False
        super().__init__(self._provider_events())

    async def _provider_events(self) -> AsyncIterator[object]:
        for event in self.events:
            yield event
        if self.forbid_after_events:
            raise RuntimeError("read after terminal event")

    async def aclose(self) -> None:
        await super().aclose()
        await anyio.lowlevel.checkpoint()
        self.closed = True


@pytest.mark.parametrize("terminal", [False, True])
async def test_responses_requires_terminal_and_stops_reading_at_terminal(
    monkeypatch: pytest.MonkeyPatch, terminal: bool
) -> None:
    events = [
        SimpleNamespace(type="response.output_text.delta", delta="done", usage=_usage())
    ]
    if terminal:
        events.append(
            SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(status="completed", output=[], usage=None),
            )
        )
    stream = Stream(events, forbid_after_events=terminal)

    async def invoke(**kwargs: object) -> object:
        return stream

    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    result = await _complete(_service())
    if terminal:
        assert result.unwrap().content == "done"
        assert result.unwrap().usage.input_tokens == 37
    else:
        assert result.failure().usage.input_tokens == 37
    assert stream.closed


@pytest.mark.parametrize("responses", [False, True])
@pytest.mark.parametrize("streaming", [False, True])
async def test_malformed_billed_response_retains_usage(
    monkeypatch: pytest.MonkeyPatch, responses: bool, streaming: bool
) -> None:
    call = SimpleNamespace(
        type="function_call",
        call_id="call",
        name="execute_python",
        arguments="invalid json",
    )
    if responses:
        response = SimpleNamespace(status="completed", output=[call], usage=_usage())
        payload = (
            Stream([SimpleNamespace(type="response.completed", response=response)])
            if streaming
            else response
        )
    else:
        function = SimpleNamespace(name="execute_python", arguments="invalid json")
        message = SimpleNamespace(
            content="",
            tool_calls=[
                SimpleNamespace(index=0, id="call", type="function", function=function)
            ],
        )
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=message, delta=message, finish_reason="tool_calls"
                )
            ],
            usage=_usage(),
        )
        payload = Stream([response]) if streaming else response

    async def invoke(**kwargs: object) -> object:
        return payload

    monkeypatch.setattr(
        module.litellm, "aresponses" if responses else "acompletion", invoke
    )
    result = await _complete(_service(responses=responses, stream=streaming))
    completion = result.unwrap()
    assert completion.usage.input_tokens == 37
    assert completion.malformed_call is not None
    assert completion.malformed_call.arguments == "invalid json"


@pytest.mark.parametrize("responses", [False, True])
async def test_local_cross_chunk_stop_releases_stream(
    monkeypatch: pytest.MonkeyPatch, responses: bool
) -> None:
    def event(delta: str) -> SimpleNamespace:
        if responses:
            return SimpleNamespace(
                type="response.output_text.delta",
                delta=delta,
                usage=_usage() if delta.startswith("answer") else None,
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(content=delta), finish_reason=None
                )
            ],
            usage=_usage() if delta.startswith("answer") else None,
        )

    stream = Stream([event("answer<EN"), event("D>discard")], forbid_after_events=True)

    async def invoke(**kwargs: object) -> object:
        return stream

    monkeypatch.setattr(
        module.litellm, "aresponses" if responses else "acompletion", invoke
    )
    result = await _complete(_service(responses=responses), stop=["<END>"])
    assert result.unwrap().content == "answer"
    assert result.unwrap().usage.input_tokens == 37
    assert stream.closed


async def test_request_preparation_runs_in_a_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(stream=False)
    loop_thread = threading.get_ident()
    observed: list[int] = []
    original = module.run_sync

    async def prepare(function, *args, **kwargs):
        def observed_work():
            observed.append(threading.get_ident())
            return function(*args)

        return await original(observed_work, **kwargs)

    async def invoke(**kwargs: object) -> object:
        return SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(content=[SimpleNamespace(text="done")])],
            usage=None,
        )

    monkeypatch.setattr(module, "run_sync", prepare)
    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    assert (await _complete(service)).unwrap().content == "done"
    assert observed[0] != loop_thread


async def test_diagnostics_and_debug_are_bounded_and_mask_request_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-private-credential-value"  # pragma: allowlist secret
    body = "private-prompt-marker" * 10000
    captured: list[str] = []
    sink = logger.add(lambda message: captured.append(str(message)), level="DEBUG")

    async def invoke(**kwargs: object) -> object:
        raise RuntimeError(f"Authorization: Bearer {secret}")

    monkeypatch.setattr(module.litellm, "acompletion", invoke)
    service = _service(
        responses=False,
        stream=False,
        args={
            "extra_headers": {"Authorization": f"Bearer {secret}"},
            "azure_ad_token": secret,
        },
    )
    try:
        await service.complete(
            [{"role": "user", "content": body}],
            model_name="model",
            deadline=create_local_deadline(5),
            stream_idle_timeout_seconds=1,
        )
    finally:
        logger.remove(sink)
    logs = "".join(captured)
    assert secret not in logs
    assert len(logs) < 15000


async def test_success_logs_do_not_publish_echoed_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = "test-private-success-credential"
    captured: list[str] = []
    sink = logger.add(lambda message: captured.append(str(message)), level="DEBUG")

    async def invoke(**kwargs: object) -> object:
        return SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(content=[SimpleNamespace(text=credential)])],
            usage=None,
        )

    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    try:
        result = await _complete(
            _service(
                stream=False,
                args={"extra_headers": {"Authorization": f"Bearer {credential}"}},
            )
        )
    finally:
        logger.remove(sink)
    assert result.unwrap().content == credential
    assert credential not in "".join(captured)


@pytest.mark.parametrize("responses", [False, True])
async def test_cancellation_awaits_stream_release(
    monkeypatch: pytest.MonkeyPatch, responses: bool
) -> None:
    entered = anyio.Event()

    class PendingStream(Stream):
        async def __anext__(self) -> object:
            entered.set()
            await anyio.sleep_forever()

    stream = PendingStream([])

    async def invoke(**kwargs: object) -> object:
        return stream

    monkeypatch.setattr(
        module.litellm, "aresponses" if responses else "acompletion", invoke
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        async with anyio.create_task_group() as group:
            group.start_soon(_complete, _service(responses=responses))
            await entered.wait()
            group.cancel_scope.cancel()
    assert stream.closed


async def test_preparing_one_request_does_not_block_competing_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _service(stream=False)
    healthy = _service(stream=False)
    original = module.run_sync
    entered = anyio.Event()
    release = threading.Event()
    results: list[str] = []

    async def prepare(function, *args, **kwargs):
        # Only the first caller owns the held preparation. A competing public
        # completion traverses the same worker port while that caller waits.
        hold = not entered.is_set()

        def observed_work():
            if hold:
                anyio.from_thread.run_sync(entered.set)
                release.wait()
            return function(*args)

        return await original(observed_work, **kwargs)

    async def invoke(**kwargs: object) -> object:
        return SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(content=[SimpleNamespace(text="done")])],
            usage=None,
        )

    async def competing() -> None:
        results.append((await _complete(healthy)).unwrap().content)

    monkeypatch.setattr(module, "run_sync", prepare)
    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    try:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async with anyio.create_task_group() as pending:
                pending.start_soon(_complete, service)
                await entered.wait()
                async with anyio.create_task_group() as competing_calls:
                    for _ in range(24):
                        competing_calls.start_soon(competing)
                release.set()
    finally:
        release.set()
    assert results == ["done"] * 24


@pytest.mark.parametrize("first_outcome", ["success", "failure", "cancellation"])
async def test_retained_media_bytes_are_reused_after_each_outcome(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first_outcome: str
) -> None:
    image = tmp_path / "retained.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nimmutable admitted image")
    original = Path.read_bytes
    reads = 0

    def read(path: Path) -> bytes:
        nonlocal reads
        if path == image:
            reads += 1
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    entered = anyio.Event()
    calls = 0

    class PendingStream(Stream):
        async def __anext__(self) -> object:
            entered.set()
            await anyio.sleep_forever()

    async def invoke(**kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1 and first_outcome == "failure":
            raise RuntimeError("injected transport failure")
        if calls == 1 and first_outcome == "cancellation":
            return PendingStream([])
        return Stream(
            [
                SimpleNamespace(type="response.output_text.delta", delta="done"),
                SimpleNamespace(
                    type="response.completed",
                    response=SimpleNamespace(status="completed", output=[], usage=None),
                ),
            ]
        )

    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    service = _service()
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "media_ref",
                    "path": str(image),
                    "resource_id": str(
                        derive_resource_id(IdempotencyKey(f"provider-media:{image}"))
                    ),
                    "source_path": str(image),
                    "filename": "retained.png",
                    "media_type": "image/png",
                    "sha256": "a" * 64,
                }
            ],
        }
    ]

    async def complete() -> Result[ModelCompletion, ProviderError]:
        return await service.complete(
            messages,
            model_name="model",
            deadline=create_local_deadline(5),
            stream_idle_timeout_seconds=1,
        )

    if first_outcome == "cancellation":
        async with anyio.create_task_group() as group:
            group.start_soon(complete)
            await entered.wait()
            group.cancel_scope.cancel()
    elif first_outcome == "failure":
        assert (await complete()).failure().provider_called
    else:
        assert (await complete()).unwrap().content == "done"
    assert (await complete()).unwrap().content == "done"
    assert calls == 2
    assert reads == 1


@pytest.mark.parametrize("failed_preparation", [1, 2])
async def test_preparation_failure_records_only_requests_actually_sent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failed_preparation: int
) -> None:
    image = tmp_path / "refused.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\nimmutable admitted image")
    service = _service()
    original = module.run_sync
    preparations = 0
    requests = 0

    async def prepare(function, *args, **kwargs):
        nonlocal preparations
        preparations += 1
        if preparations == failed_preparation:
            raise OSError("injected media preparation failure")
        return await original(function, *args, **kwargs)

    class RejectedRequest(RuntimeError):
        status_code = 400

    async def invoke(**kwargs: object) -> object:
        nonlocal requests
        requests += 1
        raise RejectedRequest("image refused")

    monkeypatch.setattr(module, "run_sync", prepare)
    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    messages: list[LLMMessage] = [
        {
            "role": "user",
            "content": [
                {
                    "type": "media_ref",
                    "path": str(image),
                    "resource_id": str(
                        derive_resource_id(IdempotencyKey(f"provider-media:{image}"))
                    ),
                    "source_path": str(image),
                    "filename": "refused.png",
                    "media_type": "image/png",
                    "sha256": "a" * 64,
                }
            ],
        }
    ]
    result = await service.complete(
        messages,
        model_name="model",
        deadline=create_local_deadline(5),
        stream_idle_timeout_seconds=1,
    )
    error = result.failure()
    assert error.provider_called is False
    assert error.usage is None
    assert len(error.calls()) == requests == failed_preparation - 1


async def test_expired_preparation_does_not_open_a_provider_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    remaining = iter([1.0, 0.0])
    monkeypatch.setattr(
        LocalDeadline,
        "transport_timeout_seconds",
        lambda _deadline, _now: next(remaining),
    )
    requests: list[object] = []

    async def invoke(**kwargs: object) -> object:
        requests.append(kwargs)
        return SimpleNamespace(
            status="completed",
            output=[SimpleNamespace(content=[SimpleNamespace(text="done")])],
            usage=None,
        )

    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    error = (await _complete(_service(stream=False))).failure()
    assert error.provider_called is False
    assert len(error.calls()) == len(requests) == 0


@pytest.mark.parametrize("caller_cancelled", [False, True])
async def test_stalled_cleanup_holder_does_not_skip_other_holders(
    monkeypatch: pytest.MonkeyPatch, caller_cancelled: bool
) -> None:
    entered = anyio.Event()
    scopes: list[anyio.CancelScope] = []

    def cleanup_scope(_seconds: float, *, shield: bool = False) -> anyio.CancelScope:
        scope = anyio.CancelScope(shield=shield)
        scopes.append(scope)
        return scope

    async def stuck_close() -> None:
        entered.set()
        await anyio.sleep_forever()

    response = Stream([])
    stream = Stream(
        [
            SimpleNamespace(type="response.output_text.delta", delta="done"),
            SimpleNamespace(
                type="response.completed",
                response=SimpleNamespace(status="completed", output=[], usage=None),
            ),
        ]
    )

    class TransportStream(ChatSdkStream[object]):
        streaming_response = SimpleNamespace(aclose=stuck_close)

    stream.completion_stream = TransportStream(stream.completion_stream)
    stream.response = response

    async def invoke(**kwargs: object) -> object:
        return stream

    monkeypatch.setattr(stream_owner.anyio, "move_on_after", cleanup_scope)
    monkeypatch.setattr(module.litellm, "aresponses", invoke)
    async with anyio.create_task_group() as group:
        group.start_soon(_complete, _service())
        await entered.wait()
        if caller_cancelled:
            group.cancel_scope.cancel()
        scopes[0].cancel()
    assert response.closed
    assert stream.closed


async def test_fragmented_chat_tool_arguments_and_reasoning_are_lossless(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code = "payload = " + repr("x" * 65536)
    arguments = json.dumps({"code": code})
    fragments = [
        arguments[index : index + 64] for index in range(0, len(arguments), 64)
    ]
    events: list[object] = []
    for fragment in fragments:
        events.append(
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        delta=SimpleNamespace(
                            content="",
                            reasoning_content="r",
                            tool_calls=[
                                SimpleNamespace(
                                    index=0,
                                    id="call",
                                    function=SimpleNamespace(
                                        name="execute_python", arguments=fragment
                                    ),
                                )
                            ],
                        ),
                        finish_reason=None,
                    )
                ],
                usage=None,
            )
        )
    stream = Stream(events)

    async def invoke(**kwargs: object) -> object:
        return stream

    monkeypatch.setattr(module.litellm, "acompletion", invoke)
    completion = (await _complete(_service(responses=False))).unwrap()
    assert completion.tool_calls[0].arguments == {"code": code}
    assert completion.reasoning_content == "r" * len(fragments)
    assert stream.closed


@pytest.mark.parametrize("responses", [False, True])
@pytest.mark.parametrize("header_source", ["response", "exception"])
async def test_retry_after_hint_survives_the_litellm_complete_boundary(
    monkeypatch: pytest.MonkeyPatch, responses: bool, header_source: str
) -> None:
    response = httpx.Response(
        429,
        headers={"Retry-After": "7"} if header_source == "response" else {},
        request=httpx.Request("POST", "https://provider.test/v1"),
    )

    async def invoke(**kwargs: object) -> object:
        raise RateLimitError(
            "retry later",
            llm_provider="openai",
            model="gpt-5-mini",
            response=response,
            headers={"Retry-After": "7"} if header_source == "exception" else None,
        )

    monkeypatch.setattr(
        module.litellm, "aresponses" if responses else "acompletion", invoke
    )
    result = await _complete(_service(responses=responses))

    assert result.failure().retry_after_seconds == 7.0


@pytest.mark.parametrize("streaming", [False, True])
async def test_chat_reasoning_fields_round_trip_on_a_correction(
    monkeypatch: pytest.MonkeyPatch, streaming: bool
) -> None:
    thinking = {"type": "thinking", "thinking": "because", "signature": "signed"}
    captured: list[dict[str, object]] = []

    async def invoke(**kwargs: object) -> object:
        captured.append(kwargs)
        message = SimpleNamespace(
            content="Done as text.",
            reasoning_content="because",
            thinking_blocks=[thinking],
        )
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(message=message, delta=message, finish_reason="stop")
            ],
            usage=_usage(),
        )
        return Stream([response]) if streaming else response

    monkeypatch.setattr(module.litellm, "acompletion", invoke)
    service = _service(responses=False, stream=streaming)
    first = (await _complete(service)).unwrap()
    assert first.reasoning_content == "because"
    assert first.reasoning_continuity is None
    await service.complete(
        [
            LLMMessage(
                role="assistant",
                content=first.content,
                reasoning_continuity=first.reasoning_continuity,
            ),
            LLMMessage(role="user", content="Call the tool."),
        ],
        model_name="model",
        deadline=create_local_deadline(5),
        stream_idle_timeout_seconds=1,
    )
    messages = captured[1]["messages"]
    assert isinstance(messages, list)
    assert messages[0].get("reasoning_content") is None
    assert messages[0].get("thinking_blocks") is None
    assert "reasoning_continuity" not in messages[0]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.anyio
async def test_anthropic_keeps_only_signed_thinking_for_the_latest_answered_call(
    monkeypatch: pytest.MonkeyPatch,
    streaming: bool,
) -> None:
    signed = {"type": "thinking", "thinking": "because", "signature": "signature"}
    redacted = {"type": "redacted_thinking", "data": "encrypted"}
    captured = []

    class ThinkingStream:
        def __aiter__(self):
            return self.events()

        async def events(self):
            yield response

        async def aclose(self):
            return None

    call = {
        "id": "toolu_latest",
        "type": "function",
        "function": {
            "name": "execute_python",
            "arguments": '{"code":"answer = 1"}',
        },
    }
    message = SimpleNamespace(
        content="Calling Python.",
        reasoning_content="because",
        thinking_blocks=[signed, redacted],
        tool_calls=[call],
    )
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(message=message, delta=message, finish_reason="tool_calls")
        ],
        usage=_usage(),
    )

    async def invoke(**kwargs):
        captured.append(kwargs)
        return ThinkingStream() if streaming else response

    monkeypatch.setattr(module.litellm, "acompletion", invoke)
    service = module.LiteLLMService(
        ProviderInferenceConfig(
            default_model_id="model",
            seed=0,
            models={
                "model": ProviderModelConfig(
                    model_name="claude-sonnet-4-6",
                    provider="anthropic",
                    stream=streaming,
                    args={"thinking": {"type": "enabled", "budget_tokens": 1024}},
                )
            },
        ),
        "model",
    )
    first = (await _complete(service)).unwrap()
    assert first.reasoning_content == "because"
    assert first.reasoning_continuity is not None
    old_call = {**call, "id": "toolu_old"}
    messages = [
        LLMMessage(role="user", content="Start."),
        LLMMessage(
            role="assistant",
            content=first.content,
            tool_calls=[old_call],
            reasoning_continuity=first.reasoning_continuity,
        ),
        LLMMessage(role="tool", content="old result", tool_call_id="toolu_old"),
        LLMMessage(role="user", content="Next."),
        LLMMessage(
            role="assistant",
            content=first.content,
            tool_calls=[call],
            reasoning_continuity=first.reasoning_continuity,
        ),
        LLMMessage(role="tool", content="latest result", tool_call_id="toolu_latest"),
        LLMMessage(role="user", content="Next Step."),
    ]
    (
        await service.complete(
            messages,
            model_name="model",
            deadline=create_local_deadline(5),
            stream_idle_timeout_seconds=1,
        )
    ).unwrap()
    sent = captured[1]["messages"]
    assert sent[1].get("thinking_blocks") is None
    assert sent[4]["thinking_blocks"] == [signed, redacted]
    assert sent[4].get("reasoning_content") is None
    # A format correction answers no native call, so no signature is required.
    (
        await service.complete(
            [
                *messages,
                LLMMessage(role="assistant", content="Prose."),
                LLMMessage(role="user", content="Use a call."),
            ],
            model_name="model",
            deadline=create_local_deadline(5),
            stream_idle_timeout_seconds=1,
        )
    ).unwrap()
    assert all(item.get("thinking_blocks") is None for item in captured[2]["messages"])

    disabled = (
        await service.complete(
            messages,
            model_name="model",
            deadline=create_local_deadline(5),
            stream_idle_timeout_seconds=1,
            request_kwargs={"thinking": {"type": "disabled"}},
        )
    ).unwrap()
    assert disabled.reasoning_continuity is None
    assert all(item.get("thinking_blocks") is None for item in captured[3]["messages"])
