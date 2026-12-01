from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

import anyio
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.plugin.media_delivery import MEDIA_HISTORY_KEY
from perdura.abi.plugin.provider import (
    PROMPT_SESSION_ID_KEY,
    LLMMessage,
    ModelReasoningContinuity,
    NativeToolChoicePolicy,
    PromptCacheDirective,
    ProviderErrorCode,
    fingerprint_prompt_cache_prefix,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.responses_input import project_responses_input
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.primitive.idempotency import IdempotencyKey

litellm = _litellm_bind("litellm")


def _responses_service() -> LiteLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                stream=False,
            )
        },
    )
    return LiteLLMService(
        project_provider_config(config, {}),
        "responses-model",
    )


def _responses_result() -> SimpleNamespace:
    return SimpleNamespace(
        status="completed",
        output=[SimpleNamespace(content=[SimpleNamespace(text="done")])],
        usage=None,
    )


@pytest.mark.asyncio
async def test_responses_kwargs_force_required_single_step_tool() -> None:
    service = _responses_service()

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "run it"}],
        temperature=0.0,
        request_kwargs={
            "tools": [
                {
                    "type": "function",
                    "name": "execute_python",
                    "parameters": {"type": "object"},
                }
            ],
            "native_tool_choice_policy": NativeToolChoicePolicy.REQUIRED_SINGLE,
        },
        timeout=60.0,
    )

    assert kwargs["tool_choice"] == "required"
    assert kwargs["parallel_tool_calls"] is False


@pytest.mark.asyncio
async def test_responses_kwargs_limit_reasoning_to_current_turn() -> None:
    service = _responses_service()

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "run it"}],
        temperature=0.0,
        request_kwargs={
            "include": ["other.field"],
            "reasoning": {"context": "all_turns", "effort": "high"},
        },
        timeout=60.0,
    )

    assert kwargs["include"] == ["other.field"]
    assert kwargs["reasoning"] == {"context": "current_turn", "effort": "high"}


@pytest.mark.asyncio
async def test_responses_extra_headers_configured_via_args_reach_the_kwargs() -> None:
    """EXTRA-HEADERS-REACH-THE-REQUEST (Responses half): the same per-model
    `args.extra_headers` merge path `test_service.py` proves for Chat
    Completions also survives untouched into `_build_responses_kwargs`."""

    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                stream=False,
                args={"extra_headers": {"chatgpt-account-id": "acct_123"}},
            )
        },
    )
    service = LiteLLMService(project_provider_config(config, {}), "responses-model")

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "run it"}],
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert kwargs["extra_headers"] == {"chatgpt-account-id": "acct_123"}


def _responses_service_with_headers(headers: dict[str, str]) -> LiteLLMService:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="responses-model",
        models={
            "responses-model": ModelConfig(
                model_name="gpt-5-mini",
                provider="responses",
                stream=False,
                args={"extra_headers": headers},
            )
        },
    )
    return LiteLLMService(project_provider_config(config, {}), "responses-model")


@pytest.mark.asyncio
async def test_responses_completion_names_its_conversation_in_a_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SESSION-001, SESSION-004, SESSION-006: the conversation identity reaches
    litellm as a request header merged with the operator's own headers, and the
    neutral key it arrived on is consumed rather than passed on: the call's
    argument names are the same as they are without it."""

    captured: list[dict[str, object]] = []

    async def _fake_aresponses(**kwargs: object) -> SimpleNamespace:
        captured.append(dict(kwargs))
        return _responses_result()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )
    service = _responses_service_with_headers({"chatgpt-account-id": "acct_123"})
    messages: list[LLMMessage] = [{"role": "user", "content": "run it"}]

    named = await service.complete(
        messages,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={PROMPT_SESSION_ID_KEY: "perdura:v1:conversation"},
    )
    unnamed = await service.complete(
        messages,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={},
    )

    assert named.unwrap().content == "done"
    assert unnamed.unwrap().content == "done"
    named_call, unnamed_call = captured
    assert named_call["extra_headers"] == {
        "chatgpt-account-id": "acct_123",
        "session_id": "perdura:v1:conversation",
    }
    assert unnamed_call["extra_headers"] == {"chatgpt-account-id": "acct_123"}
    assert set(named_call) == set(unnamed_call)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case_value_1",),
    [
        pytest.param("session_id", id="a_configured_session_id_is_not_overwritten"),
        pytest.param("SESSION_ID", id="a_configured_session_id_wins_whatever_its_case"),
    ],
)
async def test_a_configured_session_id_is_not_overwritten(case_value_1: str) -> None:
    service = _responses_service_with_headers({case_value_1: "operator-chosen"})
    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "run it"}],
        temperature=0.0,
        request_kwargs={PROMPT_SESSION_ID_KEY: "perdura:v1:derived"},
        timeout=60.0,
    )
    assert kwargs["extra_headers"] == {case_value_1: "operator-chosen"}


def _chat_service(
    *,
    provider: str = "openai",
    headers: dict[str, str] | None = None,
) -> LiteLLMService:
    args: dict[str, object] = {}
    if headers is not None:
        args["extra_headers"] = headers
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="chat-model",
        models={
            "chat-model": ModelConfig(
                model_name="gpt-4.1-mini",
                provider=provider,
                stream=True,
                args=args,
            )
        },
    )
    return LiteLLMService(project_provider_config(config, {}), "chat-model")


def _chat_result() -> SimpleNamespace:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="done"),
                finish_reason="stop",
            )
        ],
        usage=None,
    )


@pytest.mark.asyncio
async def test_the_chat_route_names_its_conversation_in_a_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SESSION-004: the Chat Completions route names its conversation exactly
    as the Responses route does -- merged with the operator's own headers, and
    with the neutral key consumed rather than passed on, so the call's argument
    names are the same as they are without it."""

    captured: list[dict[str, object]] = []

    async def _fake_acompletion(**kwargs: object) -> SimpleNamespace:
        captured.append(dict(kwargs))
        return _chat_result()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.acompletion",
        _fake_acompletion,
    )
    service = _chat_service(headers={"x-operator": "acct_123"})
    service.stream = False
    messages: list[LLMMessage] = [{"role": "user", "content": "run it"}]

    named = await service.complete(
        messages,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="chat-model",
        request_kwargs={PROMPT_SESSION_ID_KEY: "perdura:v1:conversation"},
    )
    unnamed = await service.complete(
        messages,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="chat-model",
        request_kwargs={},
    )

    assert named.unwrap().content == "done"
    assert unnamed.unwrap().content == "done"
    named_call, unnamed_call = captured
    assert named_call["extra_headers"] == {
        "x-operator": "acct_123",
        "session_id": "perdura:v1:conversation",
    }
    assert unnamed_call["extra_headers"] == {"x-operator": "acct_123"}
    assert set(named_call) == set(unnamed_call)


@pytest.mark.asyncio
async def test_a_chat_request_without_an_identity_names_no_conversation() -> None:
    """SESSION-003: with no identity the Chat route's kwargs are what they were
    before a conversation could be named at all."""

    service = _chat_service()
    messages: list[LLMMessage] = [{"role": "user", "content": "run it"}]

    named = await _sent_request(
        service,
        messages,
        temperature=0.0,
        request_kwargs={PROMPT_SESSION_ID_KEY: "perdura:v1:conversation"},
        timeout=60.0,
    )
    unnamed = await _sent_request(
        service,
        messages,
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert named == {
        **unnamed,
        "extra_headers": {"session_id": "perdura:v1:conversation"},
    }


@pytest.mark.asyncio
async def test_a_configured_chat_session_id_wins_whatever_its_case() -> None:
    """SESSION-006: the Chat route follows the same precedence rule as the
    Responses route."""

    service = _chat_service(headers={"Session_Id": "operator-chosen"})

    kwargs = await _sent_request(
        service,
        [{"role": "user", "content": "run it"}],
        temperature=0.0,
        request_kwargs={PROMPT_SESSION_ID_KEY: "perdura:v1:derived"},
        timeout=60.0,
    )

    assert kwargs["extra_headers"] == {"Session_Id": "operator-chosen"}


@pytest.mark.asyncio
async def test_the_anthropic_messages_wire_names_no_conversation() -> None:
    """SESSION-004: `provider="anthropic"` is built by this same Chat builder
    but litellm puts it on the Anthropic Messages wire, which carries no
    conversation header: its request is what it was, and the neutral key
    reaches neither a header nor a keyword argument."""

    service = _chat_service(provider="anthropic")
    messages: list[LLMMessage] = [{"role": "user", "content": "run it"}]

    named = await _sent_request(
        service,
        messages,
        temperature=0.0,
        request_kwargs={PROMPT_SESSION_ID_KEY: "perdura:v1:conversation"},
        timeout=60.0,
    )
    unnamed = await _sent_request(
        service,
        messages,
        temperature=0.0,
        request_kwargs={},
        timeout=60.0,
    )

    assert named == unnamed


@pytest.mark.asyncio
async def test_responses_completion_sends_protocol_native_text_and_image(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    image_path = tmp_path / "photo.png"
    image_bytes = b"fake-png-payload"
    image_path.write_bytes(image_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(image_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-image:{stored.digest}"))
    captured: dict[str, object] = {}

    async def _fake_aresponses(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return _responses_result()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )

    result = await _responses_service().complete(
        [
            {"role": "system", "content": "use the image"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "look at this"},
                    {
                        "type": "media_ref",
                        "path": str(store.resolve_content_path(stored.locator)),
                        "filename": "photo.png",
                        "media_type": "image/png",
                        "sha256": str(stored.digest),
                        "source_path": str(image_path),
                        "resource_id": str(resource_id),
                    },
                ],
            },
        ],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
    )

    assert result.unwrap().content == "done"
    assert captured["store"] is False
    assert captured["instructions"] == "use the image"
    input_items = captured["input"]
    assert isinstance(input_items, list)
    content = input_items[0]["content"]
    assert content == [
        {"type": "input_text", "text": "look at this"},
        {
            "type": "input_image",
            "image_url": (
                f"data:image/png;base64,{base64.b64encode(image_bytes).decode('ascii')}"
            ),
        },
    ]


@pytest.mark.asyncio
async def test_responses_completion_projects_tool_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def _fake_aresponses(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return _responses_result()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )

    assistant_message: LLMMessage = {
        "role": "assistant",
        "content": "",
        "tool_calls": [
            {
                "id": "fc_abc123",
                "type": "function",
                "function": {"name": "terminal", "arguments": {"cmd": "pwd"}},
            }
        ],
    }
    result = await _responses_service().complete(
        [
            {"role": "user", "content": "run this"},
            assistant_message,
            {
                "role": "tool",
                "tool_call_id": "fc_abc123",
                "content": '{"ok":true}',
            },
        ],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
    )

    assert result.unwrap().content == "done"
    assert captured["input"] == [
        {
            "role": "user",
            "content": [{"type": "input_text", "text": "run this"}],
        },
        {
            "type": "function_call",
            "call_id": "call_abc123",
            "name": "terminal",
            "arguments": '{"cmd": "pwd"}',
        },
        {
            "type": "function_call_output",
            "call_id": "call_abc123",
            "output": '{"ok":true}',
        },
    ]


@pytest.mark.asyncio
async def test_responses_completion_keeps_provider_cache_key_and_drops_unsupported_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def _fake_aresponses(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return _responses_result()

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )
    prefix = "stable prefix"
    directive = PromptCacheDirective(
        message_index=1,
        content_characters=len(prefix),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content="system",
            first_user_prefix=prefix,
        ),
    )
    service = _responses_service()
    service.inference_args["prompt_cache_options"] = {
        "mode": "explicit",
        "ttl": "30m",
    }
    service.inference_args["prompt_cache_breakpoint"] = {"mode": "explicit"}

    result = await service.complete(
        [
            {"role": "system", "content": "system"},
            {"role": "user", "content": prefix + " suffix"},
        ],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
        request_kwargs={"prompt_cache_directive": directive},
    )

    assert result.unwrap().content == "done"
    assert isinstance(captured["prompt_cache_key"], str)
    assert captured["store"] is False


@pytest.mark.asyncio
async def test_responses_completion_rejects_unknown_content_before_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    async def _unexpected_aresponses(**_: object) -> SimpleNamespace:
        nonlocal called
        called = True
        raise AssertionError("invalid content reached the Responses transport")

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _unexpected_aresponses,
    )

    result = await _responses_service().complete(
        [
            {
                "role": "user",
                "content": [{"type": "chat_only_block", "value": "bad"}],
            }
        ],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
    )
    error = result.failure()
    assert error.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert error.provider_called is False
    assert error.calls() == ()
    assert called is False


@pytest.mark.asyncio
async def test_responses_completion_omits_reasoning_continuity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Returned reasoning items do not become replayable request data."""

    captured: dict[str, object] = {}

    class _ReasoningOutputItem(SimpleNamespace):
        def model_dump(self, mode: str = "json") -> dict[str, object]:
            del mode
            return {
                "type": "reasoning",
                "id": "rs_001",
                "encrypted_content": "enc_abc",
                "summary": [],
            }

    class _MessageOutputItem(SimpleNamespace):
        def model_dump(self, mode: str = "json") -> dict[str, object]:
            del mode
            return {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "done"}],
            }

    async def _fake_aresponses(**kwargs: object) -> SimpleNamespace:
        captured.update(kwargs)
        return SimpleNamespace(
            status="completed",
            output=[
                _ReasoningOutputItem(type="reasoning"),
                _MessageOutputItem(
                    type="message", content=[SimpleNamespace(text="done")]
                ),
            ],
            usage=None,
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.service.litellm.aresponses",
        _fake_aresponses,
    )

    result = await _responses_service().complete(
        [{"role": "user", "content": "hi"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=5.0,
        model_name="responses-model",
    )

    completion = result.unwrap()
    assert captured["reasoning"]["context"] == "current_turn"
    assert completion.reasoning_continuity is None


_WIRE_RESPONSE: dict[str, object] = {
    "id": "resp_1",
    "object": "response",
    "created_at": 0,
    "status": "completed",
    "model": "glm-5.3-flash",
    "output": [
        {
            "type": "message",
            "id": "msg_1",
            "status": "completed",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "hi", "annotations": []}],
        }
    ],
    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
}


class _ResponsesWireServer:
    """A local Responses endpoint that records each request's `stream` field and
    answers in the shape that field asked for: an SSE stream or one JSON body."""

    def __init__(self) -> None:
        self.wire_stream_fields: list[object] = []
        recorded = self.wire_stream_fields

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = json.loads(
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                )
                recorded.append(body.get("stream"))
                if body.get("stream") is True:
                    self._answer_with_events()
                else:
                    self._answer_with_body()

            def _answer_with_events(self) -> None:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = (
                    {
                        "type": "response.output_text.delta",
                        "item_id": "msg_1",
                        "output_index": 0,
                        "content_index": 0,
                        "delta": "hi",
                        "sequence_number": 1,
                    },
                    {
                        "type": "response.completed",
                        "response": _WIRE_RESPONSE,
                        "sequence_number": 2,
                    },
                )
                for event in events:
                    self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

            def _answer_with_body(self) -> None:
                payload = json.dumps(_WIRE_RESPONSE).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    @property
    def api_base(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}/v1"

    def __enter__(self) -> _ResponsesWireServer:
        self._thread.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5.0)


@pytest.fixture
def isolated_litellm_model_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep a model a test's service declares out of the process-wide litellm
    model table that every later test reads."""

    monkeypatch.setattr(litellm, "model_cost", dict(litellm.model_cost))
    monkeypatch.setattr(
        litellm,
        "open_ai_chat_completion_models",
        set(litellm.open_ai_chat_completion_models),
    )
    yield


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
async def test_a_configured_stream_reaches_the_wire_for_a_model_litellm_does_not_know() -> (
    None
):
    """A model configured to stream is streamed by the provider, whatever
    litellm's own model table says about it: the request the endpoint receives
    asks for a stream, so the first token arrives while the model is still
    generating rather than after it has finished."""

    with _ResponsesWireServer() as server:
        config = ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="unlisted-model",
            models={
                "unlisted-model": ModelConfig(
                    model_name="glm-5.3-flash",
                    provider="responses",
                    stream=True,
                    api_base=server.api_base,
                    api_key="test-key",  # pragma: allowlist secret
                )
            },
        )
        service = LiteLLMService(project_provider_config(config, {}), "unlisted-model")
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            result = await service.complete(
                [{"role": "user", "content": "hi"}],
                deadline=create_local_deadline(60.0),
                stream_idle_timeout_seconds=5.0,
                model_name="unlisted-model",
            )

    assert result.unwrap().content == "hi"
    assert server.wire_stream_fields == [True]


def test_project_responses_input_omits_earlier_reasoning_and_message_copies() -> None:
    continuity = ModelReasoningContinuity(
        model_id="gpt-5-mini",
        items=[
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"},
            {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "replayed"}],
            },
        ],
    )
    message: LLMMessage = {
        "role": "assistant",
        "content": "",
        "reasoning_continuity": continuity,
    }

    _instructions, input_items = project_responses_input(
        [{"role": "user", "content": "hi"}, message],
    )

    kinds = [item.get("type") or item.get("role") for item in input_items]
    assert kinds == ["user"]


def test_project_responses_input_drops_reasoning_continuity_on_model_mismatch() -> None:
    continuity = ModelReasoningContinuity(
        model_id="gpt-5-mini-previous",
        items=[{"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}],
    )
    message: LLMMessage = {
        "role": "assistant",
        "content": "answer",
        "reasoning_continuity": continuity,
    }

    _instructions, input_items = project_responses_input(
        [message],
    )

    assert input_items == [
        {"role": "assistant", "content": [{"type": "output_text", "text": "answer"}]}
    ]


def _replayed_pair(
    *, continuity: ModelReasoningContinuity | None = None
) -> list[LLMMessage]:
    """One rendered call/result pair as it crosses the ABI (RTC-008)."""

    call: LLMMessage = {
        "role": "assistant",
        "content": "Looking it up.",
        "tool_calls": [
            {
                "id": "call-2",
                "type": "function",
                "function": {
                    "name": "execute_python",
                    "arguments": '{"code": "print(1)"}',
                },
            }
        ],
    }
    if continuity is not None:
        call["reasoning_continuity"] = continuity
    return [
        {"role": "user", "content": "question"},
        call,
        {"role": "tool", "content": "[stdout]\n1", "tool_call_id": "call-2"},
        {"role": "user", "content": "next"},
    ]


def test_project_responses_input_keeps_the_call_pair_without_reasoning() -> None:
    continuity = ModelReasoningContinuity(
        model_id="gpt-5-mini",
        items=[{"type": "reasoning", "id": "rs_1", "encrypted_content": "enc"}],
    )

    _instructions, input_items = project_responses_input(
        _replayed_pair(continuity=continuity),
    )

    assert input_items == [
        {"role": "user", "content": [{"type": "input_text", "text": "question"}]},
        {
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Looking it up."}],
        },
        {
            "type": "function_call",
            "call_id": "call-2",
            "name": "execute_python",
            "arguments": '{"code": "print(1)"}',
        },
        {"type": "function_call_output", "call_id": "call-2", "output": "[stdout]\n1"},
        {"role": "user", "content": [{"type": "input_text", "text": "next"}]},
    ]


async def _sent_request(
    service,
    messages,
    *,
    temperature,
    request_kwargs=None,
    kwargs=None,
    timeout,
    media_history=None,
):
    """Observe the request dispatched by the public completion boundary."""

    captured = []

    async def receive(**arguments):
        captured.append(arguments)
        raise RuntimeError("Recording SDK stops after receiving the request")

    options = dict(request_kwargs if request_kwargs is not None else kwargs or {})
    if media_history is not None:
        options[MEDIA_HISTORY_KEY] = media_history
    with (
        patch("perdura.plugins.builtin.litellm.service.litellm.acompletion", receive),
        patch("perdura.plugins.builtin.litellm.service.litellm.aresponses", receive),
    ):
        result = await service.complete(
            messages,
            temperature=temperature,
            deadline=create_local_deadline(timeout),
            stream_idle_timeout_seconds=timeout,
            model_name=service.model_name,
            request_kwargs=options,
        )
    assert captured, result
    sent = captured[0]
    # The public deadline decreases while request preparation runs.
    assert 0 < sent.pop("timeout") <= timeout
    return sent
