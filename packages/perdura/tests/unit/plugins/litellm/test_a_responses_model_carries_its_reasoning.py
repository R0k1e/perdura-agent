"""Earlier reasoning is stripped from actual requests, except required native fields.

Each test sends two consecutive requests the way a native Inference does
(`to_llm_message`, `snapshot_request_kwargs`) into a real `LiteLLMService`
whose endpoint is a local HTTP server, and reads what that server received.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import patch

import anyio
import httpx
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.window_policies import window_policy
from litellm.llms.custom_httpx.aiohttp_transport import LiteLLMAiohttpTransport
from perdura.abi.notice.agent_context import TimezonePolicy
from perdura.abi.notice.data_plane_observation import AgentDataPlaneNamespaceObservation
from perdura.abi.notice.retained_turn_window import RetainedTurnWindow
from perdura.abi.plugin.provider import (
    ModelCompletion,
    ProviderError,
)
from perdura.app.code_tool_contract import code_tool_request_kwargs
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.execution.model_request import (
    snapshot_request_kwargs,
    to_llm_message,
)
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.kernel.execution.agent_prompt import (
    AGENT_PROMPT_CONTRACT_VERSION,
    AgentPromptSnapshot,
    ContextPrefix,
)
from perdura.kernel.execution.agent_prompt_segments import (
    AgentGenerationTurn,
    CurrentState,
    FullStateReason,
    StateSegmentForm,
)
from perdura.kernel.execution.profile_config import ModelConfig, RetryConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.litellm.service import LiteLLMService
from perdura.primitive.identities import ContextId, SecretName, StepId, StepSeq
from perdura.primitive.secrets import EnvRef
from returns.result import Failure, Result

litellm = _litellm_bind("litellm")

_MODEL_ID = "configured-model"
_CONTEXT_ID = ContextId("context-a")
_API_MODEL = "reasoner-x1"
_ENCRYPTED = "enc-of-step-0"
_CALL_ID = "call_step_0"
_REFUSAL_CODE = "include_not_supported_by_this_upstream"
_INCLUDE = "reasoning.encrypted_content"
_KEY_NAME = "LOCAL_ENDPOINT_KEY"

_FUNCTION_CALL_ITEM: dict[str, object] = {
    "type": "function_call",
    "id": "fc_step_0",
    "call_id": _CALL_ID,
    "name": "code",
    "arguments": json.dumps({"code": "answer = 1"}),
    "status": "completed",
}
_USAGE: dict[str, object] = {
    "input_tokens": 1,
    "output_tokens": 1,
    "total_tokens": 2,
}


@dataclass(frozen=True)
class _Upstream:
    """How the local endpoint answers.

    `reasons`: its output opens with a `reasoning` item, which carries
    encrypted content only when the request asked for it. `thin_terminal`: a
    streamed answer's terminal event carries no output items, so the items
    reach the client only as they are streamed. `refuses_include`: a request
    naming the include is answered 400.
    """

    reasons: bool = True
    thin_terminal: bool = False
    refuses_include: bool = False


@dataclass
class _Endpoint:
    upstream: _Upstream
    paths: list[str] = field(default_factory=list)
    bodies: list[dict[str, object]] = field(default_factory=list)
    api_base: str = ""

    def output_for(self, body: dict[str, object]) -> list[dict[str, object]]:
        items: list[dict[str, object]] = []
        if self.upstream.reasons:
            reasoning: dict[str, object] = {
                "type": "reasoning",
                "id": "rs_step_0",
                "summary": [],
            }
            include = body.get("include")
            if isinstance(include, list) and _INCLUDE in include:
                reasoning["encrypted_content"] = _ENCRYPTED
            items.append(reasoning)
        items.append(_FUNCTION_CALL_ITEM)
        return items


def _handler_for(endpoint: _Endpoint) -> type[BaseHTTPRequestHandler]:
    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = json.loads(
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
            )
            endpoint.paths.append(self.path)
            endpoint.bodies.append(body)
            if self.path.endswith("/chat/completions"):
                if body.get("stream") is True:
                    self._chat_events()
                else:
                    self._json(200, _chat_answer())
                return
            include = body.get("include")
            if (
                endpoint.upstream.refuses_include
                and isinstance(include, list)
                and _INCLUDE in include
            ):
                self._json(
                    400,
                    {
                        "error": {
                            "message": _REFUSAL_CODE,
                            "type": "invalid_request_error",
                            "param": "include",
                            "code": _REFUSAL_CODE,
                        }
                    },
                )
                return
            output = endpoint.output_for(body)
            if body.get("stream") is True:
                self._events(output)
            else:
                self._json(200, _response(output))

        def _chat_events(self) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            message = _chat_answer()["choices"][0]["message"]
            deltas = [
                (
                    {
                        "role": "assistant",
                        "reasoning_content": message["reasoning_content"],
                    },
                    None,
                ),
                (
                    {"tool_calls": [{"index": 0, **message["tool_calls"][0]}]},
                    "tool_calls",
                ),
            ]
            for delta, finish in deltas:
                chunk = {
                    "id": "chatcmpl-1",
                    "object": "chat.completion.chunk",
                    "created": 0,
                    "model": _API_MODEL,
                    "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                }
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def _events(self, output: list[dict[str, object]]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            events: list[dict[str, object]] = [
                {
                    "type": "response.output_item.done",
                    "output_index": index,
                    "item": item,
                    "sequence_number": index + 1,
                }
                for index, item in enumerate(output)
            ]
            terminal = [] if endpoint.upstream.thin_terminal else output
            events.append(
                {
                    "type": "response.completed",
                    "response": _response(terminal),
                    "sequence_number": len(output) + 1,
                }
            )
            for event in events:
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()

        def _json(self, status: int, payload: dict[str, object]) -> None:
            encoded = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    return _Handler


def _response(output: list[dict[str, object]]) -> dict[str, object]:
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 0,
        "status": "completed",
        "model": _API_MODEL,
        "output": output,
        "usage": _USAGE,
    }


def _chat_answer() -> dict[str, object]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": _API_MODEL,
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "because answer is one",
                    "tool_calls": [
                        {
                            "id": _CALL_ID,
                            "type": "function",
                            "function": {
                                "name": "code",
                                "arguments": json.dumps({"code": "answer = 1"}),
                            },
                        }
                    ],
                },
            }
        ],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
    }


@pytest.fixture
def isolated_litellm_model_table(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Keep the model these services declare out of the process-wide litellm
    model table that every later test reads."""

    monkeypatch.setattr(litellm, "model_cost", dict(litellm.model_cost))
    monkeypatch.setattr(
        litellm,
        "open_ai_chat_completion_models",
        set(litellm.open_ai_chat_completion_models),
    )
    yield


async def _complete(
    service: LiteLLMService, snapshot: AgentPromptSnapshot
) -> Result[ModelCompletion, ProviderError]:
    """Send one snapshot the way a native Inference sends its first request."""

    return await service.complete(
        [to_llm_message(message) for message in snapshot.provider_messages],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=RetryConfig().stream_idle_timeout_seconds,
        model_name=_MODEL_ID,
        request_kwargs=snapshot_request_kwargs(
            snapshot,
            context_id=_CONTEXT_ID,
            model_id=_MODEL_ID,
            tool_options={**code_tool_request_kwargs()},
        ),
        context_id=_CONTEXT_ID,
    )

    def invalidate(self) -> None:
        return None


def _first_step() -> AgentPromptSnapshot:
    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        observation_is_call_result=False,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=window_policy(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="system",
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "task",
                    "title": "Task",
                    "body": "{}",
                    "placement": "definition",
                },
            ),
        ),
        retained_turns=(),
        current_mailbox_content="do it",
        current_step_index=StepSeq(0),
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
    )


def _second_step(first: ModelCompletion) -> AgentPromptSnapshot:
    """The Step after `first`: it retains that turn and answers its call."""

    return AgentPromptSnapshot(
        current_state=CurrentState(
            form=StateSegmentForm.FULL,
            full_sections=(),
            full_reason=FullStateReason.NO_ANCHOR,
        ),
        definition_change_pending=False,
        namespace_observation=AgentDataPlaneNamespaceObservation(
            functions=(), handles=(), variables=(), variable_memory_total_bytes=0
        ),
        current_visible_messages=(),
        window_policy=window_policy(
            RetainedTurnWindow.unbounded(), replay_retained_calls=True
        ),
        dashboard_assembly=None,
        contract_version=AGENT_PROMPT_CONTRACT_VERSION,
        static_prompt_content="system",
        context_prefix=ContextPrefix(
            sections=(
                {
                    "kind": "task",
                    "title": "Task",
                    "body": "{}",
                    "placement": "definition",
                },
            ),
        ),
        retained_turns=(
            AgentGenerationTurn(
                step_id=StepId("step-0"),
                step_index=StepSeq(0),
                mailbox_content="do it",
                completion=first,
            ),
        ),
        current_mailbox_content="continue",
        observations_content="answer is 1",
        observation_is_call_result=True,
        current_step_index=StepSeq(1),
        current_inbox_message_ids=(),
        timezone_policy=TimezonePolicy(),
    )


@dataclass(frozen=True)
class _TwoSteps:
    first: Result[ModelCompletion, ProviderError]
    second: Result[ModelCompletion, ProviderError] | None
    paths: tuple[str, ...]
    bodies: tuple[dict[str, object], ...]


@contextmanager
def _deepseek_answered_by(local_base: str) -> Iterator[None]:
    """Keep DeepSeek the configured endpoint; only the connection is local."""

    def locally[T: httpx.AsyncBaseTransport](
        send: Callable[[T, httpx.Request], Awaitable[httpx.Response]],
    ) -> Callable[[T, httpx.Request], Awaitable[httpx.Response]]:
        async def handle(transport: T, request: httpx.Request) -> httpx.Response:
            assert request.url.host == "api.deepseek.com"
            local = httpx.URL(local_base)
            request.url = local.copy_with(path=f"/v1{request.url.path}")
            return await send(transport, request)

        return handle

    with (
        patch.object(
            httpx.AsyncHTTPTransport,
            "handle_async_request",
            locally(httpx.AsyncHTTPTransport.handle_async_request),
        ),
        patch.object(
            LiteLLMAiohttpTransport,
            "handle_async_request",
            locally(LiteLLMAiohttpTransport.handle_async_request),
        ),
    ):
        yield


async def _run_two_steps(
    upstream: _Upstream,
    *,
    provider: str = "responses",
    stream: bool = True,
    model_args: dict[str, object] | None = None,
    deepseek_endpoint: bool = False,
) -> _TwoSteps:
    endpoint = _Endpoint(upstream)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _handler_for(endpoint))
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    local_base = f"http://127.0.0.1:{server.server_address[1]}/v1"
    try:
        config = ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id=_MODEL_ID,
            models={
                _MODEL_ID: ModelConfig(
                    model_name=_API_MODEL,
                    provider=provider,
                    stream=stream,
                    args=model_args or {},
                    api_base="https://api.deepseek.com"
                    if deepseek_endpoint
                    else local_base,
                    api_key=EnvRef(env_name=SecretName(_KEY_NAME)),
                )
            },
        )
        service = LiteLLMService(
            project_provider_config(config, {_KEY_NAME: "local-endpoint"}),
            _MODEL_ID,
        )
        transport = (
            _deepseek_answered_by(local_base) if deepseek_endpoint else nullcontext()
        )
        with transport:
            with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
                first = await _complete(service, _first_step())
                second = (
                    None
                    if isinstance(first, Failure)
                    else await _complete(service, _second_step(first.unwrap()))
                )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)
    return _TwoSteps(
        first=first,
        second=second,
        paths=tuple(endpoint.paths),
        bodies=tuple(endpoint.bodies),
    )


def _input_items(body: dict[str, object]) -> list[dict[str, object]]:
    raw = body["input"]
    assert isinstance(raw, list)
    return [
        {str(key): value for key, value in item.items()}
        for item in raw
        if isinstance(item, dict)
    ]


def _reasoning_items(body: dict[str, object]) -> list[dict[str, object]]:
    return [item for item in _input_items(body) if item.get("type") == "reasoning"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
@pytest.mark.parametrize(
    ("stream", "thin_terminal"),
    [(True, False), (True, True), (False, False)],
    ids=["streamed", "streamed-with-a-thin-terminal", "one-body"],
)
async def test_responses_retained_steps_strip_earlier_reasoning(
    stream: bool, thin_terminal: bool
) -> None:
    """Retained native calls survive while earlier reasoning is stripped."""

    steps = await _run_two_steps(_Upstream(thin_terminal=thin_terminal), stream=stream)

    first = steps.first.unwrap()
    assert steps.second is not None
    assert steps.second.unwrap().tool_calls[0].call_id == _CALL_ID
    assert [body.get("reasoning") for body in steps.bodies] == [
        {"context": "current_turn"}
    ] * 2
    assert first.reasoning_continuity is None
    assert _reasoning_items(steps.bodies[0]) == []
    assert _reasoning_items(steps.bodies[1]) == []
    assert any(
        item.get("type") == "function_call" for item in _input_items(steps.bodies[1])
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
async def test_chat_retained_steps_strip_earlier_reasoning() -> None:
    """Ordinary Chat keeps reasoning observable without replaying it."""

    unset = await _run_two_steps(_Upstream(), provider="openai", stream=False)

    assert unset.second is not None
    assert len(unset.paths) == 2
    assert all(path.endswith("/chat/completions") for path in unset.paths)
    assert [body.get("include") for body in unset.bodies] == [None, None]
    assert unset.first.unwrap().reasoning_content == "because answer is one"
    assert all(
        message.get("reasoning_content") is None
        for message in unset.bodies[1]["messages"]
    )
    assert unset.first.unwrap().reasoning_continuity is None
    assert unset.second.unwrap().reasoning_continuity is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
async def test_an_upstream_that_returns_no_reasoning_leaves_nothing_to_carry() -> None:
    """RRC-NO-REASONING-RETURNED-NOTHING-CARRIED."""

    steps = await _run_two_steps(_Upstream(reasons=False))

    assert steps.first.unwrap().reasoning_continuity is None
    assert steps.second is not None
    assert steps.second.unwrap().tool_calls[0].call_id == _CALL_ID
    assert _reasoning_items(steps.bodies[1]) == []
    call_ids = [
        item["call_id"]
        for item in _input_items(steps.bodies[1])
        if item.get("type") == "function_call"
    ]
    assert call_ids == [_CALL_ID]


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
async def test_an_upstream_without_encrypted_include_support_accepts_the_request() -> (
    None
):
    """A route need not support encrypted reasoning for requests to succeed."""

    steps = await _run_two_steps(_Upstream(refuses_include=True))

    assert steps.second is not None
    steps.second.unwrap()
    assert [body.get("include") for body in steps.bodies] == [None, None]


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
@pytest.mark.parametrize("stream", [False, True])
async def test_deepseek_tools_require_native_reasoning_even_after_new_user(
    stream: bool,
) -> None:
    steps = await _run_two_steps(
        _Upstream(), provider="openai", stream=stream, deepseek_endpoint=True
    )
    assert steps.second is not None
    steps.second.unwrap()
    assert steps.first.unwrap().reasoning_content == "because answer is one"
    messages = steps.bodies[1]["messages"]
    assistant = next(message for message in messages if message["role"] == "assistant")
    assert assistant["reasoning_content"] == "because answer is one"
    assert messages[-1]["role"] == "user"
    assert assistant.get("thinking_blocks") is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
async def test_deepseek_with_thinking_disabled_does_not_keep_earlier_reasoning() -> (
    None
):
    steps = await _run_two_steps(
        _Upstream(),
        provider="openai",
        deepseek_endpoint=True,
        stream=False,
        model_args={"extra_body": {"thinking": {"type": "disabled"}}},
    )
    assert steps.second is not None
    steps.second.unwrap()
    assert steps.first.unwrap().reasoning_content == "because answer is one"
    assert steps.first.unwrap().reasoning_continuity is None
    assert all(body.get("thinking") == {"type": "disabled"} for body in steps.bodies)
    assert all(
        message.get("reasoning_content") is None
        for message in steps.bodies[1]["messages"]
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_litellm_model_table")
async def test_a_dropped_thinking_keyword_cannot_disable_required_deepseek_reasoning() -> (
    None
):
    steps = await _run_two_steps(
        _Upstream(),
        provider="openai",
        stream=False,
        deepseek_endpoint=True,
        model_args={"thinking": {"type": "disabled"}},
    )
    assert steps.second is not None
    steps.second.unwrap()
    assert all(body.get("thinking") is None for body in steps.bodies)
    assistant = next(
        message
        for message in steps.bodies[1]["messages"]
        if message["role"] == "assistant"
    )
    assert assistant["reasoning_content"] == "because answer is one"
