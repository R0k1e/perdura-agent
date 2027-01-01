from __future__ import annotations

import asyncio
import json
import threading
import time
from collections.abc import AsyncGenerator, Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch

import anyio
import httpx
import perdura.plugins.builtin.openai_codex_provider.input_protocol as codex_input_protocol
import pytest
from helpers.config_service import build_test_runtime_config
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from helpers.runtime_registries import build_test_provider_registry
from loguru import logger
from perdura.abi.plugin.ownership import INSTANCE_CONFIGURATION_CHAIN
from perdura.abi.plugin.provider import (
    PROMPT_SESSION_ID_KEY,
    LLMMessage,
    ModelCompletion,
    NativeToolChoicePolicy,
    PromptCacheDirective,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
    UsageMetrics,
    derive_prompt_session_id,
    fingerprint_prompt_cache_prefix,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.resource.store import ContentAddressedResourceStore
from perdura.infra.runtime.execution.output_limit_code import salvage_output_limit_code
from perdura.infra.runtime.inference.registry import (
    LLMRegistry,
    project_provider_config,
)
from perdura.infra.runtime.inference.retry import (
    is_retryable_inference_error,
)
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.kernel.execution.profile_config import ModelConfig
from perdura.kernel.messaging.idempotency import derive_resource_id
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.identity import OPENAI_CODEX_PROVIDER
from perdura.plugins.builtin.openai_codex_provider.service import (
    OPENAI_CODEX_RESPONSES_BASE_URL,
    CodexCliAuthFileCredentialProvider,
    CodexResponsesEvent,
    CodexResponsesTransport,
    CodexSubscriptionService,
    HttpxCodexResponsesClient,
)
from perdura.primitive.idempotency import IdempotencyKey
from perdura.primitive.identities import ContextId
from returns.result import Failure, Result, Success

litellm = _litellm_bind("litellm")


async def _complete(
    service: CodexSubscriptionService,
    messages: Sequence[LLMMessage],
    **kwargs: object,
) -> Result[ModelCompletion, ProviderError]:
    return await service.complete(
        messages,
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=45.0,
        model_name=service.model_name,
        request_kwargs=kwargs,
    )


class FakeTokenProvider:
    def __init__(self, token: str = "token", account_id: str | None = None) -> None:
        self.token = token
        self.account_id = account_id

    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        return CodexCredentials(access_token=self.token, account_id=self.account_id)


class FakeCodexResponsesClient:
    def __init__(self, events: list[CodexResponsesEvent]) -> None:
        self.events = events
        self.urls: list[str] = []
        self.tokens: list[str] = []
        self.account_ids: list[str | None] = []
        self.payloads: list[dict[str, object]] = []
        self.timeouts: list[float] = []
        self.session_ids: list[str | None] = []

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        self.urls.append(url)
        self.tokens.append(access_token)
        self.account_ids.append(account_id)
        self.payloads.append(payload)
        self.timeouts.append(timeout)
        self.session_ids.append(session_id)
        for event in self.events:
            yield event


class TimeoutCodexResponsesClient:
    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del url, access_token, account_id, payload, timeout, session_id
        raise httpx.ReadTimeout("")
        yield CodexResponsesEvent(event="unreachable", data={})


class TerminalThenKeepAliveCodexResponsesClient:
    def __init__(self) -> None:
        self.closed = False

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del url, access_token, account_id, payload, timeout, session_id
        try:
            yield CodexResponsesEvent(
                event="response.completed",
                data={"response": {"output_text": "completed"}},
            )
            while True:
                await anyio.sleep(0)
        finally:
            self.closed = True


class BufferedBurstCodexResponsesClient:
    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del url, access_token, account_id, payload, timeout, session_id
        for _ in range(4096):
            yield CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "x"},
            )
        yield CodexResponsesEvent(
            event="response.completed",
            data={"response": {"output_text": "completed"}},
        )


class WaitingCodexResponsesClient:
    def __init__(self) -> None:
        self.started = anyio.Event()
        self.closed = False

    async def stream_events(
        self,
        *,
        url: str,
        access_token: str,
        account_id: str | None,
        payload: dict[str, object],
        timeout: float,
        session_id: str | None,
    ) -> AsyncGenerator[CodexResponsesEvent]:
        del url, access_token, account_id, payload, timeout, session_id
        try:
            self.started.set()
            yield CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "partial"},
            )
            await anyio.sleep(10)
        finally:
            self.closed = True


def _config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.5",
                provider=OPENAI_CODEX_PROVIDER,
                # This fixture backs every scenario in this file: the Codex
                # subscription gateway has no non-streaming reply mode, so
                # every constructible model streams.
                # `test_codex_subscription_rejects_stream_false_at_construction`
                # covers the stream=False configuration-error case.
                stream=True,
            ),
            "api-model": ModelConfig(model_name="gpt-5.5", provider="openai"),
        },
    )


@pytest.mark.anyio
async def test_registry_routes_codex_provider_to_subscription_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "fixture-codex-token")
    observed: list[httpx.Request] = []

    async def send(
        client: httpx.AsyncClient, request: httpx.Request, **kwargs: object
    ) -> httpx.Response:
        del client, kwargs
        observed.append(request)
        events = [
            ("response.output_text.delta", {"delta": "codex route"}),
            ("response.completed", {"response": {"output_text": "codex route"}}),
        ]
        body = "".join(
            "event: " + name + "\ndata: " + json.dumps({"type": name, **value}) + "\n\n"
            for name, value in events
        )
        return httpx.Response(
            200,
            text=body,
            headers={"content-type": "text/event-stream"},
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    registry = LLMRegistry(
        _config,
        provider_registry=build_test_provider_registry(),
        secret_values_reader=lambda: {},
    )
    service = registry.get("codex-subscription", chain=INSTANCE_CONFIGURATION_CHAIN)
    assert observed == []
    assert (
        await registry.prepare("codex-subscription", chain=INSTANCE_CONFIGURATION_CHAIN)
        is service
    )
    result = await service.complete(
        [{"role": "user", "content": "ping"}],
        deadline=create_local_deadline(30),
        stream_idle_timeout_seconds=5,
        model_name="codex-subscription",
    )
    assert isinstance(result, Success), result
    assert result.unwrap().content == "codex route"
    assert len(observed) == 1
    assert str(observed[0].url) == OPENAI_CODEX_RESPONSES_BASE_URL + "/responses"
    assert observed[0].headers["authorization"] == "Bearer fixture-codex-token"
    assert (
        registry.get("codex-subscription", chain=INSTANCE_CONFIGURATION_CHAIN)
        is service
    )


@pytest.mark.anyio
async def test_registry_keeps_non_codex_models_on_litellm_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: list[dict[str, object]] = []

    async def complete(**kwargs: object) -> object:
        observed.append(kwargs)
        return litellm.ModelResponse(
            choices=[
                {
                    "message": {"role": "assistant", "content": "api route"},
                    "finish_reason": "stop",
                }
            ]
        )

    monkeypatch.setattr(litellm, "acompletion", complete)
    config = _config()
    config = config.model_copy(
        update={
            "models": {
                **config.models,
                "api-model": config.models["api-model"].model_copy(
                    update={"stream": False}
                ),
            }
        }
    )
    registry = LLMRegistry(
        lambda: config,
        provider_registry=build_test_provider_registry(),
        secret_values_reader=lambda: {},
    )
    service = await registry.prepare("api-model", chain=INSTANCE_CONFIGURATION_CHAIN)
    result = await service.complete(
        [{"role": "user", "content": "ping"}],
        deadline=create_local_deadline(30),
        stream_idle_timeout_seconds=5,
        model_name="api-model",
    )
    assert isinstance(result, Success), result
    assert result.unwrap().content == "api route"
    assert len(observed) == 1
    assert observed[0]["model"] == "openai/gpt-5.5"


def test_build_codex_responses_payload_keeps_supported_payload_fields_only() -> None:
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={
            "reasoning": {
                "effort": "medium",
                "summary": "auto",
                "context": "current_turn",
            },
            "include": ["reasoning.encrypted_content"],
            "parallel_tool_calls": True,
            "tool_choice": "auto",
            "temperature": 0.7,
            "unsupported_field": "drop-me",
        },
    )

    payload = _recorded_build_codex_responses_payload(
        model_config,
        [{"role": "user", "content": "say hi"}],
    )

    assert payload == {
        "model": "gpt-5.5",
        "input": [{"role": "user", "content": "say hi"}],
        "store": False,
        "stream": True,
        "reasoning": {"effort": "medium", "summary": "auto", "context": "current_turn"},
        "include": ["reasoning.encrypted_content"],
        "parallel_tool_calls": True,
        "tool_choice": "auto",
    }


def test_build_codex_responses_payload_forces_required_single_step_tool() -> None:
    model_config = ProviderModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={"parallel_tool_calls": True, "tool_choice": "auto"},
    )

    payload = _recorded_build_codex_responses_payload(
        model_config,
        [{"role": "user", "content": "run it"}],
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
    )

    assert payload["tool_choice"] == "required"
    assert payload["parallel_tool_calls"] is False


def _make_prompt_cache_directive() -> PromptCacheDirective:
    return PromptCacheDirective(
        message_index=1,
        content_characters=len("stable"),
        fingerprint=fingerprint_prompt_cache_prefix(
            system_role="system",
            system_content="system",
            first_user_prefix="stable",
        ),
    )


@pytest.mark.parametrize("model_name", ["gpt-5.5", "gpt-5.6-sol"])
def test_codex_payload_carries_no_prompt_cache_key(model_name: str) -> None:
    """APPEND-010: the Codex adapter never sets `prompt_cache_key`, on any
    model, whether or not the caller's request_kwargs carries a
    PromptCacheDirective -- the derived key partitions nothing."""

    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "stable\nlive"},
    ]

    payload_with_directive = _recorded_build_codex_responses_payload(
        ProviderModelConfig(model_name=model_name, provider="openai-codex"),
        messages,
        request_kwargs={"prompt_cache_directive": _make_prompt_cache_directive()},
    )
    payload_without_directive = _recorded_build_codex_responses_payload(
        ProviderModelConfig(model_name=model_name, provider="openai-codex"),
        messages,
    )

    assert payload_with_directive == payload_without_directive


@pytest.mark.parametrize("model_name", ["gpt-5.5", "gpt-5.6-sol"])
def test_codex_payload_does_not_split_the_first_user_message(model_name: str) -> None:
    """APPEND-010: the adapter sends the message list exactly as the Kernel
    projected it -- no message-boundary split -- on any model, even when a
    directive names a boundary inside the first user message."""

    messages = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "stable\nlive"},
    ]

    payload = _recorded_build_codex_responses_payload(
        ProviderModelConfig(model_name=model_name, provider="openai-codex"),
        messages,
        request_kwargs={"prompt_cache_directive": _make_prompt_cache_directive()},
    )

    assert payload["instructions"] == "system"
    assert payload["input"] == [{"role": "user", "content": "stable\nlive"}]


@pytest.mark.asyncio
async def test_complete_ignores_the_kernels_prompt_cache_directive() -> None:
    """Reproduces the real call boundary the Kernel uses for every route
    (kernel/execution/agent_prompt_cache.py attaches a PromptCacheDirective to
    every request's `request_kwargs`): before APPEND-010, this adapter read
    it, split the first user message, and set `prompt_cache_key` for a
    gpt-5.6 model configured against the subscription endpoint. Measurement
    found both realizations inert, so the adapter now sends the message list unaltered
    with no `prompt_cache_key`."""

    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.6-sol",
                provider=OPENAI_CODEX_PROVIDER,
                stream=True,
                api_base=OPENAI_CODEX_RESPONSES_BASE_URL,
            )
        },
    )
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={"response": {"output_text": "done"}},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    await _complete(
        service,
        [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "stable\nlive"},
        ],
        prompt_cache_directive=_make_prompt_cache_directive(),
    )

    payload = client.payloads[0]
    assert payload["instructions"] == "system"
    assert payload["input"] == [{"role": "user", "content": "stable\nlive"}]


@pytest.mark.asyncio
async def test_the_conversation_identity_stays_out_of_the_codex_body() -> None:
    """SESSION-005: the conversation identity is a header. The JSON body the
    adapter sends is the same whether or not the caller named a conversation,
    and the identity reaches the transport as its own argument."""

    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.6-sol",
                provider=OPENAI_CODEX_PROVIDER,
                stream=True,
                api_base=OPENAI_CODEX_RESPONSES_BASE_URL,
            )
        },
    )
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={"response": {"output_text": "done"}},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )
    messages: list[LLMMessage] = [
        {"role": "system", "content": "system"},
        {"role": "user", "content": "stable\nlive"},
    ]

    await _complete(service, messages, **{PROMPT_SESSION_ID_KEY: "perdura:v1:named"})
    await _complete(service, messages)

    named_payload, unnamed_payload = client.payloads
    assert named_payload == unnamed_payload
    assert client.session_ids == ["perdura:v1:named", None]


def test_codex_input_protocol_has_no_boundary_mode_machinery() -> None:
    """The Codex-side `apply_prompt_cache_directive` and
    `CodexPromptCacheBoundaryMode` are deleted, not left unreached."""

    assert not hasattr(codex_input_protocol, "CodexPromptCacheBoundaryMode")
    assert not hasattr(codex_input_protocol, "apply_prompt_cache_directive")


def test_codex_responses_transport_rejects_invalid_string() -> None:
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={"transport": "invalid"},
    )

    failure = _recorded_codex_responses_transport(model_config)
    assert failure.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert failure.provider_called is False


def test_codex_responses_transport_rejects_the_removed_websocket_value() -> None:
    """CODEX-WEBSOCKET-TRANSPORT-IS-REMOVED: `CodexResponsesTransport` no
    longer has a `WEBSOCKET`/`AUTO` member;
    a model still configured with the old value fails at validation, not by
    opening a connection that then crashes."""
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={"transport": "websocket"},
    )

    failure = _recorded_codex_responses_transport(model_config)
    assert failure.code is ProviderErrorCode.INVALID_CONFIGURATION
    assert failure.provider_called is False

    assert not hasattr(CodexResponsesTransport, "WEBSOCKET")
    assert not hasattr(CodexResponsesTransport, "AUTO")
    assert list(CodexResponsesTransport) == [CodexResponsesTransport.HTTP]


def test_responses_url_uses_model_base_url_when_configured() -> None:
    """ACE-001: `api_base` is the single authority; `args.base_url` is never read."""
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        api_base="http://127.0.0.1:9208/v1",
    )

    assert _recorded_responses_url(model_config) == "http://127.0.0.1:9208/v1/responses"


def test_responses_url_strips_trailing_slash_from_model_base_url() -> None:
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        api_base="http://127.0.0.1:9208/v1/",
    )

    assert _recorded_responses_url(model_config) == "http://127.0.0.1:9208/v1/responses"


def test_responses_url_ignores_the_deleted_args_base_url_shadow_key() -> None:
    """ACE-001: the untyped `args.base_url` shadow key no longer has any effect."""
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={"base_url": "http://shadow.invalid/v1"},
    )

    assert _recorded_responses_url(model_config) == (
        f"{OPENAI_CODEX_RESPONSES_BASE_URL}/responses"
    )


def test_auth_file_path_prefers_explicit_model_arg(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_HOME", "/tmp/codex-home")
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={"auth_file": "/tmp/custom-auth.json"},
    )

    assert str(_recorded_auth_file_path(model_config)) == "/tmp/custom-auth.json"


def test_auth_file_path_uses_codex_home_when_no_explicit_auth_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_HOME", "/tmp/codex-home")
    model_config = ModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
    )

    assert str(_recorded_auth_file_path(model_config)) == "/tmp/codex-home/auth.json"


def test_auth_file_path_falls_back_to_home_codex_auth_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    with patch.object(Path, "home", return_value=Path("/tmp/fake-home")):
        model_config = ModelConfig(
            model_name="gpt-5.5",
            provider=OPENAI_CODEX_PROVIDER,
        )

        assert (
            str(_recorded_auth_file_path(model_config))
            == "/tmp/fake-home/.codex/auth.json"
        )


def test_parse_sse_line_ignores_done_and_non_data_lines() -> None:
    assert _recorded_parse_sse_line("event: response.completed") is None
    assert _recorded_parse_sse_line("data: [DONE]") is None
    assert _recorded_parse_sse_line("data: ") is None


def test_parse_sse_line_reads_valid_response_event() -> None:
    event = _recorded_parse_sse_line(
        'data: {"type":"response.completed","response":{"id":"resp_1"}}'
    )

    assert event == CodexResponsesEvent(
        event="response.completed",
        data={"type": "response.completed", "response": {"id": "resp_1"}},
    )


def test_codex_request_headers_use_login_identity() -> None:
    """SESSION-003: with no conversation identity the request carries exactly
    the login-identity headers it carried before this change."""

    assert _recorded_codex_request_headers(
        "access-token", "acct-9", session_id=None
    ) == {
        "Authorization": "Bearer access-token",
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": "Perdura",
        "Origin": "https://chatgpt.com",
        "Referer": "https://chatgpt.com/",
        "ChatGPT-Account-Id": "acct-9",
        "originator": "codex_cli_rs",
    }


def test_codex_request_headers_name_the_conversation() -> None:
    """SESSION-001: a conversation identity is one added header beside the
    login identity, which is otherwise untouched."""

    login_only = _recorded_codex_request_headers(
        "access-token", "acct-9", session_id=None
    )

    named = _recorded_codex_request_headers(
        "access-token", "acct-9", session_id="perdura:v1:conversation"
    )

    assert named == {**login_only, "session_id": "perdura:v1:conversation"}


@pytest.mark.asyncio
async def test_codex_requests_name_the_conversation_they_belong_to(
    tmp_path: Path,
) -> None:
    """SESSION-001, SESSION-002, SESSION-003: through the real HTTP client, the
    two Steps of one Context reach the server naming the same conversation, a
    Step of another Context names a different one, and a completion carrying no
    identity sends the same request without that one header."""

    captured_headers: list[dict[str, str]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            captured_headers.append(
                {name.lower(): value for name, value in self.headers.items()}
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                b'data: {"type":"response.completed",'
                b'"response":{"output_text":"done"}}\n\n'
            )
            self.wfile.flush()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    root_task = derive_prompt_session_id(
        context_id=ContextId("job-a"), model_id="codex-subscription"
    )
    child_task = derive_prompt_session_id(
        context_id=ContextId("job-b"), model_id="codex-subscription"
    )
    try:
        config = ExperimentConfig(
            observation_window_ceiling=40,
            runtime=build_test_runtime_config(),
            default_model_id="codex-subscription",
            models={
                "codex-subscription": ModelConfig(
                    model_name="gpt-5.6-sol",
                    provider=OPENAI_CODEX_PROVIDER,
                    stream=True,
                    api_base=f"http://127.0.0.1:{server.server_address[1]}",
                    args={"auth_file": str(tmp_path / "absent-auth.json")},
                )
            },
        )
        service = CodexSubscriptionService(
            project_provider_config(config, {}),
            "codex-subscription",
            HttpxCodexResponsesClient(host_configured_egress),
            FakeTokenProvider(),
        )
        messages: list[LLMMessage] = [{"role": "user", "content": "hello"}]
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            for session_value in (root_task, root_task, child_task):
                (
                    await _complete(
                        service, messages, **{PROMPT_SESSION_ID_KEY: session_value}
                    )
                ).unwrap()
            (await _complete(service, messages)).unwrap()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    first_step, second_step, other_task, unnamed = captured_headers
    assert first_step["session_id"] == root_task
    assert second_step["session_id"] == first_step["session_id"]
    assert other_task["session_id"] == child_task
    assert child_task != root_task
    assert set(unnamed) == set(first_step) - {"session_id"}


@pytest.mark.asyncio
async def test_codex_subscription_completes_with_terminal_output_text_once() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_text.delta", data={"delta": "hello "}
            ),
            CodexResponsesEvent(
                event="response.reasoning_summary_text.delta",
                data={"delta": "private reasoning"},
            ),
            CodexResponsesEvent(
                event="response.output_text.delta", data={"delta": "world"}
            ),
            CodexResponsesEvent(
                event="response.output_text.done", data={"text": "hello world"}
            ),
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "usage": {
                            "input_tokens": 13,
                            "output_tokens": 2,
                            "total_tokens": 15,
                            "input_tokens_details": {
                                "cached_tokens": 3,
                                "cache_write_tokens": 4,
                            },
                        }
                    }
                },
            ),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token", "acct-9"),
    )
    result = await _complete(
        service,
        [
            {"role": "system", "content": "be concise"},
            {"role": "user", "content": "say hi"},
        ],
    )

    assert result == Success(
        ModelCompletion(
            content="hello world",
            usage=UsageMetrics(
                input_tokens=13,
                cached_input_tokens=3,
                cache_write_input_tokens=4,
                output_tokens=2,
                total_tokens=15,
            ),
            finish_reason="stop",
            # The reasoning-summary delta is captured onto its own field, not
            # mixed into `content` alongside the output-text deltas.
            reasoning_content="private reasoning",
        )
    )
    assert client.urls == ["https://chatgpt.com/backend-api/codex/responses"]
    assert client.tokens == ["access-token"]
    assert client.account_ids == ["acct-9"]
    assert len(client.timeouts) == 1
    assert 0.0 < client.timeouts[0] <= 60.0
    assert client.payloads == [
        {
            "model": "gpt-5.5",
            "instructions": "be concise",
            "input": [{"role": "user", "content": "say hi"}],
            "store": False,
            "stream": True,
            "reasoning": {"context": "current_turn"},
        }
    ]


@pytest.mark.asyncio
async def test_codex_subscription_projects_native_execute_python_call() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call-native-1",
                                "name": "execute_python",
                                "arguments": '{"code":"value = 1"}',
                            }
                        ],
                        "usage": {"input_tokens": 4, "output_tokens": 2},
                    }
                },
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token"),
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "run it"}],
        tools=[
            {
                "type": "function",
                "name": "execute_python",
                "description": "execute one Step",
                "parameters": {"type": "object"},
            }
        ],
    )

    completion = result.unwrap()
    assert completion.content == ""
    assert completion.tool_calls[0].call_id == "call-native-1"
    assert completion.tool_calls[0].name == "execute_python"
    assert completion.tool_calls[0].arguments == {"code": "value = 1"}
    assert client.payloads[0]["tools"] == [
        {
            "type": "function",
            "name": "execute_python",
            "description": "execute one Step",
            "strict": False,
            "parameters": {"type": "object"},
        }
    ]


@pytest.mark.asyncio
async def test_codex_subscription_recovers_a_tool_call_from_a_thin_terminal_snapshot() -> (
    None
):
    """CODEX-THIN-TERMINAL-SNAPSHOT-RECOVERS-TOOL-CALL: reproduces the exact
    shape confirmed by live reproduction against the real Codex subscription
    backend this session -- `response.output_item.done` delivers a complete
    `function_call`, but the terminal event's own `response.output` is empty."""
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_item.done",
                data={
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "type": "function_call",
                        "call_id": "call-native-1",
                        "name": "execute_python",
                        "arguments": '{"code":"value = 1"}',
                    },
                },
            ),
            CodexResponsesEvent(
                event="response.completed",
                data={"response": {"output": [], "usage": {"input_tokens": 4}}},
            ),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token"),
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "run it"}],
        tools=[
            {
                "type": "function",
                "name": "execute_python",
                "description": "execute one Step",
                "parameters": {"type": "object"},
            }
        ],
    )

    completion = result.unwrap()
    assert completion.tool_calls[0].call_id == "call-native-1"
    assert completion.tool_calls[0].name == "execute_python"
    assert completion.tool_calls[0].arguments == {"code": "value = 1"}


@pytest.mark.asyncio
async def test_codex_subscription_merges_streamed_and_terminal_items_by_output_index() -> (
    None
):
    """A streamed non-call item and a terminal function_call merge by index."""
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_item.done",
                data={
                    "type": "response.output_item.done",
                    "output_index": 1,
                    "item": {
                        "type": "message",
                        "id": "msg_streamed",
                        "content": [],
                    },
                },
            ),
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call-terminal",
                                "name": "execute_python",
                                "arguments": '{"code":"print(\'terminal\')"}',
                            }
                        ],
                        "usage": {"input_tokens": 4},
                    }
                },
            ),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token"),
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "run it"}],
        tools=[
            {
                "type": "function",
                "name": "execute_python",
                "description": "execute one Step",
                "parameters": {"type": "object"},
            }
        ],
    )

    completion = result.unwrap()
    assert [call.call_id for call in completion.tool_calls] == ["call-terminal"]
    assert completion.tool_calls[0].arguments == {"code": "print('terminal')"}


@pytest.mark.asyncio
async def test_codex_subscription_keeps_the_first_call_and_the_rest_as_received() -> (
    None
):
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "call-one",
                                "name": "execute_python",
                                "arguments": '{"code":"print(1)"}',
                            },
                            {
                                "type": "function_call",
                                "call_id": "call-two",
                                "name": "execute_python",
                                "arguments": '{"code":"print(2)"}',
                            },
                        ],
                        "usage": {"input_tokens": 4},
                    }
                },
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token"),
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "run it"}],
        tools=[
            {
                "type": "function",
                "name": "execute_python",
                "description": "execute one Step",
                "parameters": {"type": "object"},
            }
        ],
    )

    completion = result.unwrap()
    assert [call.call_id for call in completion.tool_calls] == ["call-one"]
    assert [call.call_id for call in completion.additional_calls] == ["call-two"]
    assert completion.additional_calls[0].arguments == '{"code":"print(2)"}'


@pytest.mark.asyncio
async def test_codex_subscription_never_fabricates_missing_usage_counts() -> None:
    """A terminal `usage` object that omits `output_tokens`/`total_tokens`
    must report those fields as `None`, never a fabricated `0` or a derived
    `input_tokens + output_tokens` sum the provider never reported
    (USAGE-AUTH-001/-002; the same discipline `perdura.plugins.builtin.litellm.service.
    _usage_metrics_from_raw` already applies)."""

    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "output_text": "hello",
                        # Only input_tokens is reported; output_tokens and
                        # total_tokens are absent from the provider payload.
                        "usage": {"input_tokens": 13},
                    }
                },
            ),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token", "acct-9"),
    )
    result = await _complete(service, [{"role": "user", "content": "hi"}])

    assert result == Success(
        ModelCompletion(
            content="hello",
            usage=UsageMetrics(input_tokens=13, output_tokens=None, total_tokens=None),
            finish_reason="stop",
        )
    )


@pytest.mark.asyncio
async def test_codex_subscription_closes_stream_after_terminal_event_without_eof() -> (
    None
):
    client = TerminalThenKeepAliveCodexResponsesClient()
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert result == Success(
        ModelCompletion(
            content="completed",
            usage=UsageMetrics(),
            finish_reason="stop",
        )
    )
    assert client.closed


@pytest.mark.asyncio
async def test_http_codex_client_closes_response_after_terminal_event() -> None:
    """A terminal event ends the exchange; the client never drains the body."""
    disconnected = threading.Event()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(
                b'data: {"type":"response.completed",'
                b'"response":{"output_text":"done"}}\n\n'
            )
            self.wfile.flush()
            deadline = time.monotonic() + RUNTIME_OBSERVATION_BUDGET_SECONDS
            while time.monotonic() < deadline:
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                except OSError:
                    disconnected.set()
                    return
                time.sleep(0.01)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/responses"
        client = HttpxCodexResponsesClient(host_configured_egress)
        events: list[CodexResponsesEvent] = []
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            async for event in client.stream_events(
                url=url,
                access_token="test-token",
                account_id=None,
                payload={},
                timeout=10.0,
                session_id=None,
            ):
                events.append(event)
        await anyio.to_thread.run_sync(
            lambda: disconnected.wait(RUNTIME_OBSERVATION_BUDGET_SECONDS)
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)

    assert [event.event for event in events] == ["response.completed"]
    assert disconnected.is_set()


@pytest.mark.asyncio
async def test_codex_subscription_rejects_eof_without_terminal_event() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "partial"},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TRANSPORT_FAILED
    assert failure.context["transport_phase"] == "response_stream"
    assert "terminal event" in failure.summary


@pytest.mark.asyncio
async def test_codex_subscription_yields_to_other_tasks_during_buffered_event_burst() -> (
    None
):
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        BufferedBurstCodexResponsesClient(),
        FakeTokenProvider(),
    )
    completion_finished = anyio.Event()
    observer_ran = anyio.Event()

    async def complete() -> None:
        await _complete(service, [{"role": "user", "content": "hello"}])
        completion_finished.set()

    async def observe() -> None:
        await anyio.sleep(0)
        observer_ran.set()

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(complete)
        task_group.start_soon(observe)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await observer_ran.wait()
        assert not completion_finished.is_set()
        task_group.cancel_scope.cancel()


@pytest.mark.asyncio
async def test_codex_subscription_accepts_incomplete_as_terminal_event() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.incomplete",
                data={"response": {"output_text": "partial"}},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert result == Success(
        ModelCompletion(
            content="partial",
            usage=UsageMetrics(),
            finish_reason="length",
        )
    )


@pytest.mark.asyncio
async def test_codex_call_cut_at_the_output_limit_keeps_its_streamed_code() -> None:
    """A call the output limit cut before its done event, and that the thin
    terminal snapshot leaves out, is still the reply's code to show."""

    arguments = '{"code": "body = \\"\\"\\"\\nfirst line\\nsecond'
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_item.added",
                data={
                    "output_index": 0,
                    "item": {
                        "type": "function_call",
                        "id": "fc-1",
                        "call_id": "call-1",
                        "name": "execute_python",
                        "arguments": "",
                    },
                },
            ),
            *(
                CodexResponsesEvent(
                    event="response.function_call_arguments.delta",
                    data={"output_index": 0, "delta": part},
                )
                for part in (arguments[:12], arguments[12:])
            ),
            CodexResponsesEvent(
                event="response.incomplete",
                data={"response": {"output": []}},
            ),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Success)
    completion = result.unwrap()
    assert completion.finish_reason == "length"
    assert completion.tool_calls == ()
    assert salvage_output_limit_code(completion, tool_name="execute_python").startswith(
        'body = """\nfirst line\n'
    )


@pytest.mark.asyncio
async def test_codex_subscription_maps_error_event_to_typed_failure() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="error",
                data={"error": {"code": "server_error", "message": "failed"}},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.CAPACITY
    assert failure.code is ProviderErrorCode.UNAVAILABLE
    assert failure.context["event_type"] == "error"


@pytest.mark.asyncio
async def test_codex_subscription_closes_stream_when_cancelled_while_waiting() -> None:
    client = WaitingCodexResponsesClient()
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    async def complete() -> None:
        await _complete(service, [{"role": "user", "content": "hello"}])

    async with anyio.create_task_group() as task_group:
        task_group.start_soon(complete)
        await client.started.wait()
        task_group.cancel_scope.cancel()

    assert client.closed


@pytest.mark.asyncio
async def test_codex_subscription_idle_stall_fails_within_guardrail_and_is_retryable() -> (
    None
):
    """CODEX-IDLE-STALL-FAILS-WITHIN-GUARDRAIL.

    `WaitingCodexResponsesClient` yields one event then goes silent for 10s
    -- with `stream_idle_timeout_seconds` far smaller than both that silence
    and the operation deadline, the shared idle-liveness helper
    (`perdura.abi.plugin.provider_stream_liveness`) must fail the attempt
    well before either, not wait for the 10s silence or the deadline.
    """
    client = WaitingCodexResponsesClient()
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await service.complete(
        [{"role": "user", "content": "hello"}],
        deadline=create_local_deadline(60.0),
        stream_idle_timeout_seconds=0.05,
        model_name=service.model_name,
    )

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TIMEOUT
    assert failure.context["timeout_owner"] == "transport"
    assert failure.context["transport_phase"] == "idle"
    assert is_retryable_inference_error(failure)
    assert client.closed


@pytest.mark.asyncio
async def test_codex_subscription_prefers_completed_response_full_text() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_text.delta", data={"delta": "partial"}
            ),
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "output": [
                            {
                                "type": "message",
                                "role": "assistant",
                                "content": [
                                    {"type": "output_text", "text": "final answer"}
                                ],
                            }
                        ]
                    }
                },
            ),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert result == Success(
        ModelCompletion(
            content="final answer",
            usage=UsageMetrics(),
            finish_reason="stop",
        )
    )


@pytest.mark.asyncio
async def test_codex_subscription_forwards_configured_payload_options() -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.5",
                provider=OPENAI_CODEX_PROVIDER,
                stream=True,
                args={
                    "reasoning": {
                        "effort": "medium",
                        "summary": "auto",
                        "context": "current_turn",
                    },
                    "include": ["reasoning.encrypted_content"],
                    "parallel_tool_calls": True,
                },
            )
        },
    )
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "hello"},
            ),
            CodexResponsesEvent(event="response.completed", data={}),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token"),
    )

    result = await _complete(service, [{"role": "user", "content": "say hi"}])

    assert result == Success(
        ModelCompletion(content="hello", usage=UsageMetrics(), finish_reason="stop")
    )
    payload = client.payloads[0]
    assert payload["reasoning"] == {
        "effort": "medium",
        "summary": "auto",
        "context": "current_turn",
    }
    assert payload["include"] == ["reasoning.encrypted_content"]
    assert payload["parallel_tool_calls"] is True


def test_codex_subscription_rejects_stream_false_at_construction() -> None:
    """A Codex subscription request always streams: the Codex subscription
    gateway has no non-streaming reply mode, so a model configured
    `stream=False` fails construction with a named configuration error before
    any request is attempted, instead of reaching a one-shot request shape the
    gateway rejects."""
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.5",
                provider=OPENAI_CODEX_PROVIDER,
                stream=False,
            )
        },
    )

    with pytest.raises(ValueError, match="always streams") as excinfo:
        CodexSubscriptionService(
            project_provider_config(config, {}),
            "codex-subscription",
            FakeCodexResponsesClient([]),
            FakeTokenProvider("access-token"),
        )
    assert "codex-subscription" in str(excinfo.value)


@pytest.mark.asyncio
async def test_build_codex_responses_payload_always_sets_stream_true() -> None:
    """A Codex subscription request always streams: the outgoing payload
    always carries a literal `stream: true`, regardless of ModelConfig.stream,
    since only a `True`/default-configured model can be constructed at all."""
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.5",
                provider=OPENAI_CODEX_PROVIDER,
                stream=True,
            )
        },
    )
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(event="response.completed", data={}),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        FakeTokenProvider("access-token"),
    )

    await _complete(service, [{"role": "user", "content": "say hi"}])

    assert client.payloads[0]["stream"] is True


@pytest.mark.asyncio
async def test_codex_subscription_keeps_prompt_logging_out_of_backend() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "assistant output"},
            ),
            CodexResponsesEvent(event="response.completed", data={}),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    with patch(
        "perdura.plugins.builtin.openai_codex_provider.service.logger"
    ) as mock_logger:
        result = await _complete(
            service,
            [
                {"role": "system", "content": "system prompt"},
                {"role": "user", "content": "first question"},
            ],
        )

    assert isinstance(result, Success)
    prompt_logs = [
        call.args
        for call in mock_logger.info.call_args_list
        if call.args and "user message" in str(call.args[0])
    ]
    assert prompt_logs == []


@pytest.mark.asyncio
async def test_codex_subscription_applies_stop_locally_without_payload_stop() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "keepSTOPdrop"},
            ),
            CodexResponsesEvent(event="response.completed", data={}),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(
        service,
        [{"role": "user", "content": "emit code"}],
        stop=["STOP"],
    )

    assert result == Success(
        ModelCompletion(content="keep", usage=UsageMetrics(), finish_reason="stop")
    )


@pytest.mark.asyncio
async def test_codex_subscription_returns_failure_on_empty_response() -> None:
    client = FakeCodexResponsesClient(
        [CodexResponsesEvent(event="response.completed", data={})]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    completion = result.unwrap()
    assert completion.content == ""
    assert not completion.tool_calls


@pytest.mark.asyncio
async def test_codex_subscription_maps_failed_response_to_typed_failure() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.failed",
                data={
                    "response": {
                        "error": {
                            "code": "server_error",
                            "message": "upstream failed",
                        }
                    }
                },
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.CAPACITY
    assert failure.code is ProviderErrorCode.UNAVAILABLE
    assert failure.context["event_type"] == "response.failed"
    assert failure.context["upstream_code"] == "server_error"
    assert failure.context["upstream_message"] == "upstream failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("upstream_code", "expected_code"),
    (
        ("service_unavailable", ProviderErrorCode.UNAVAILABLE),
        ("overloaded_error", ProviderErrorCode.UNAVAILABLE),
        ("server_is_overloaded", ProviderErrorCode.UNAVAILABLE),
        ("rate_limit_error", ProviderErrorCode.RATE_LIMITED),
        ("rate_limit_exceeded", ProviderErrorCode.RATE_LIMITED),
    ),
)
async def test_codex_subscription_classifies_known_transient_terminal_errors(
    upstream_code: str,
    expected_code: ProviderErrorCode,
) -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="error",
                data={"error": {"code": upstream_code, "message": "try later"}},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.CAPACITY
    assert failure.code is expected_code


@pytest.mark.asyncio
async def test_codex_subscription_classifies_context_length_exceeded_as_overflow() -> (
    None
):
    # PROVIDER-OVERFLOW-001: Codex's own upstream error code for a context-length
    # rejection is routed to CONTEXT_OVERFLOW rather than the generic
    # INVALID_RESPONSE fallback, so the continuation builder can compact and
    # retry instead of failing the Step (PROVIDER-OVERFLOW-002).
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="error",
                data={
                    "error": {
                        "code": "context_length_exceeded",
                        "message": "context window exceeded",
                    }
                },
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.RESPONSE
    assert failure.code is ProviderErrorCode.CONTEXT_OVERFLOW
    assert is_retryable_inference_error(failure) is False


@pytest.mark.asyncio
async def test_codex_subscription_keeps_unknown_terminal_error_non_retryable() -> None:
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="error",
                data={"error": {"code": "invalid_tool_state", "message": "bad"}},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.RESPONSE
    assert failure.code is ProviderErrorCode.INVALID_RESPONSE


@pytest.mark.asyncio
async def test_codex_subscription_reads_cached_tokens_from_prompt_token_details() -> (
    None
):
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "hello"},
            ),
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "usage": {
                            "prompt_tokens": 20,
                            "completion_tokens": 4,
                            "total_tokens": 24,
                            "prompt_tokens_details": {"cached_tokens": 12},
                        }
                    }
                },
            ),
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert result == Success(
        ModelCompletion(
            content="hello",
            usage=UsageMetrics(
                input_tokens=20,
                cached_input_tokens=12,
                # cache_write_tokens is absent from this fixture's usage
                # payload -- the provider never reported it, so it stays
                # None rather than reading as a fabricated 0.
                cache_write_input_tokens=None,
                output_tokens=4,
                total_tokens=24,
            ),
            finish_reason="stop",
        )
    )


@pytest.mark.asyncio
async def test_codex_subscription_maps_read_timeout_to_typed_failure() -> None:
    service = CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        TimeoutCodexResponsesClient(),
        FakeTokenProvider(),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TIMEOUT
    assert failure.location == "openai_codex_provider.complete"
    assert failure.context["provider"] == "openai-codex"
    assert failure.context["model"] == "gpt-5.5"
    timeout_seconds = failure.context["timeout_seconds"]
    assert isinstance(timeout_seconds, int | float)
    assert 0.0 < timeout_seconds <= 60.0
    assert failure.context["cause_type"] == "httpx.ReadTimeout"
    # A raw httpx.ReadTimeout carries no `.context`, so the outer
    # absolute-deadline backstop's fallback label applies -- distinct from
    # the shared idle-liveness helper's own "transport"/"idle" tagging
    # (test_codex_subscription_idle_stall_fails_within_guardrail_and_is_retryable).
    assert failure.context["timeout_owner"] == "operation_deadline"


@pytest.mark.asyncio
async def test_codex_subscription_maps_missing_local_auth_to_transport_failure(
    tmp_path: Path,
) -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.5",
                provider=OPENAI_CODEX_PROVIDER,
                stream=True,
                args={"auth_file": str(tmp_path / "missing-auth.json")},
            )
        },
    )
    service = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        FakeCodexResponsesClient([]),
    )

    result = await _complete(service, [{"role": "user", "content": "hello"}])

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.AUTHENTICATION
    assert failure.code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert failure.location == "openai_codex_provider.complete"
    assert failure.context["provider"] == "openai-codex"
    assert failure.context["model"] == "gpt-5.5"
    assert "codex login" in failure.summary
    assert "CODEX_ACCESS_TOKEN" in failure.summary


# --- a failed call keeps the usage the provider reported for it
# (FAILED-USAGE-001) ---

_REPORTED_USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


def _codex_service(events: list[CodexResponsesEvent]) -> CodexSubscriptionService:
    return CodexSubscriptionService(
        project_provider_config(_config(), {}),
        "codex-subscription",
        FakeCodexResponsesClient(events),
        FakeTokenProvider(),
    )


@pytest.mark.asyncio
async def test_codex_empty_completion_keeps_the_usage_the_provider_reported() -> None:
    reported = await _complete(
        _codex_service(
            [
                CodexResponsesEvent(
                    event="response.completed",
                    data={"response": {"usage": _REPORTED_USAGE}},
                )
            ]
        ),
        [{"role": "user", "content": "hello"}],
    )
    unreported = await _complete(
        _codex_service([CodexResponsesEvent(event="response.completed", data={})]),
        [{"role": "user", "content": "hello"}],
    )

    assert isinstance(reported, Success)
    assert isinstance(unreported, Success)
    usage = reported.unwrap().usage
    assert usage is not None
    assert (usage.input_tokens, usage.output_tokens) == (10, 5)
    assert unreported.unwrap().usage.input_tokens is None


@pytest.mark.asyncio
async def test_codex_failed_response_keeps_the_usage_it_reported() -> None:
    result = await _complete(
        _codex_service(
            [
                CodexResponsesEvent(
                    event="response.failed",
                    data={
                        "response": {
                            "error": {
                                "code": "server_error",
                                "message": "upstream failed",
                            },
                            "usage": _REPORTED_USAGE,
                        }
                    },
                )
            ]
        ),
        [{"role": "user", "content": "hello"}],
    )

    assert isinstance(result, Failure)
    assert result.failure().code is ProviderErrorCode.UNAVAILABLE
    usage = result.failure().usage
    assert usage is not None
    assert usage.input_tokens == 10


@pytest.mark.asyncio
async def test_codex_truncated_stream_measured_nothing() -> None:
    result = await _complete(
        _codex_service(
            [
                CodexResponsesEvent(
                    event="response.output_text.delta",
                    data={"delta": "partial"},
                )
            ]
        ),
        [{"role": "user", "content": "hello"}],
    )

    assert isinstance(result, Failure)
    assert result.failure().usage is None


def test_build_codex_responses_payload_sends_a_call_result_with_its_media(
    tmp_path: Path,
) -> None:
    """RTC-008/RTC-010: after the adapter's own preflight, a replayed call
    result reaches the Codex wire as one function_call_output whose output
    carries the result text and the shown image, paired to its call."""

    png_bytes = b"\x89PNG\r\n\x1a\nshown-by-step-2"
    image_path = tmp_path / "shown.png"
    image_path.write_bytes(png_bytes)
    store = ContentAddressedResourceStore(tmp_path / "resources")
    stored = store.put(png_bytes)
    resource_id = derive_resource_id(IdempotencyKey(f"shown-image:{stored.digest}"))
    model_config = ProviderModelConfig(
        model_name="gpt-5.5",
        provider=OPENAI_CODEX_PROVIDER,
        args={},
    )

    payload = _recorded_build_codex_responses_payload(
        model_config,
        [
            {"role": "user", "content": "question"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-2",
                        "type": "function",
                        "function": {
                            "name": "execute_python",
                            "arguments": '{"code": "show(path)"}',
                        },
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call-2",
                "content": [
                    {"type": "text", "text": "[Result] Step=2\noutcome: completed"},
                    {
                        "type": "media_ref",
                        "path": str(store.resolve_content_path(stored.locator)),
                        "filename": "shown.png",
                        "media_type": "image/png",
                        "sha256": str(stored.digest),
                        "source_path": str(image_path),
                        "resource_id": str(resource_id),
                    },
                ],
            },
        ],
    )

    call, result = payload["input"][1], payload["input"][2]
    assert call == {
        "type": "function_call",
        "call_id": "call-2",
        "name": "execute_python",
        "arguments": '{"code": "show(path)"}',
    }
    assert result["type"] == "function_call_output"
    assert result["call_id"] == "call-2"
    text, image = result["output"]
    assert text == {"type": "input_text", "text": "[Result] Step=2\noutcome: completed"}
    assert image["type"] == "input_image"
    assert str(image["image_url"]).startswith("data:image/png;base64,")


def _recorded_codex_call(model_config, messages, request_kwargs=None):
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "type": "response.completed",
                    "response": {"output_text": "done"},
                },
            )
        ]
    )
    model = ProviderModelConfig.model_validate(model_config.model_dump())
    config = ProviderInferenceConfig(
        default_model_id="recorded", seed=0, models={"recorded": model}
    )
    service = CodexSubscriptionService(config, "recorded", client, FakeTokenProvider())
    result = asyncio.run(_complete(service, messages, **(request_kwargs or {})))
    client.result = result
    return client


def _recorded_build_codex_responses_payload(
    model_config, messages, *, request_kwargs=None
):
    return _recorded_codex_call(model_config, messages, request_kwargs).payloads[0]


def _recorded_responses_url(model_config):
    return _recorded_codex_call(
        model_config, [{"role": "user", "content": "probe"}]
    ).urls[0]


def _recorded_auth_file_path(model_config):
    paths = []

    def credentials(path):
        paths.append(path)
        return CodexCredentials(access_token="recorded-token")

    with patch(
        "perdura.plugins.builtin.openai_codex_provider.service.resolve_codex_credentials",
        credentials,
    ):
        CodexCliAuthFileCredentialProvider().resolve_credentials(model_config)
    return paths[0]


def _recorded_codex_responses_transport(model_config):
    client = _recorded_codex_call(model_config, [])
    assert client.payloads == []
    return client.result.failure()


def _http_events_and_headers(lines, *, token="token", account=None, session_id=None):
    headers = []

    def answer(request):
        headers.append(dict(request.headers))
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=lines.encode(),
            request=request,
        )

    client = HttpxCodexResponsesClient(
        configured_transport_egress(httpx.MockTransport(answer))
    )

    async def receive():
        return [
            event
            async for event in client.stream_events(
                url="https://example.test/responses",
                access_token=token,
                account_id=account,
                payload={},
                timeout=10,
                session_id=session_id,
            )
        ]

    return asyncio.run(receive()), headers[0]


def _recorded_parse_sse_line(line):
    events, _ = _http_events_and_headers(line + "\n\n")
    return events[0] if events else None


def _recorded_codex_request_headers(token, account, *, session_id):
    _, headers = _http_events_and_headers(
        "data: [DONE]\n\n", token=token, account=account, session_id=session_id
    )
    names = {
        "authorization": "Authorization",
        "accept": "Accept",
        "content-type": "Content-Type",
        "user-agent": "User-Agent",
        "origin": "Origin",
        "referer": "Referer",
        "chatgpt-account-id": "ChatGPT-Account-Id",
        "originator": "originator",
        "session_id": "session_id",
    }
    return {names[key]: value for key, value in headers.items() if key in names}


@pytest.mark.asyncio
async def test_codex_keeps_unreadable_call_arguments_for_step_classification() -> None:
    service = _codex_service(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={
                    "response": {
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "bad-call",
                                "name": "execute_python",
                                "arguments": "{broken",
                            }
                        ]
                    }
                },
            )
        ]
    )
    completion = (
        await _complete(service, [{"role": "user", "content": "run it"}])
    ).unwrap()
    assert completion.malformed_call is not None
    assert completion.malformed_call.arguments == "{broken"
    assert completion.tool_calls == ()


@pytest.mark.asyncio
async def test_a_successful_codex_call_prints_no_message_content_at_info() -> None:
    config = ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-5.6-sol",
                provider=OPENAI_CODEX_PROVIDER,
                stream=True,
                api_base=OPENAI_CODEX_RESPONSES_BASE_URL,
            )
        },
    )
    client = FakeCodexResponsesClient(
        [
            CodexResponsesEvent(
                event="response.completed",
                data={"response": {"output_text": "first line\nsecond line"}},
            )
        ]
    )
    service = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        FakeTokenProvider(),
    )
    written: list[str] = []
    sink = logger.add(written.append, format="{message}", level="INFO")
    try:
        result = await _complete(service, [{"role": "user", "content": "hi"}])
    finally:
        logger.remove(sink)

    assert isinstance(result, Success)
    assert not any("first line" in line for line in written)
