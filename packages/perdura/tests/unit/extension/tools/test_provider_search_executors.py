"""Behavior tests for provider-declared server-side web-search executors.

Each provider plugin owns its search transport (model, headers, token, SSE
parsing) behind the ``ProviderSearchExecutor`` contract. These tests exercise
that transport directly through ``ProviderSearchRequest``/``ProviderSearchRow``,
independent of the web plugin that injects the httpx client.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import select
import socket
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NoReturn
from unittest.mock import MagicMock

import anyio
import httpx
import pytest
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonObject
from perdura.abi.plugin.context import PluginRuntimeContext
from perdura.abi.plugin.provider import ProviderModelMetadata
from perdura.abi.plugin.provider_search import (
    ProviderSearchError,
    ProviderSearchRequest,
    ProviderSearchRow,
)
from perdura.abi.plugin.upstream_error import CREDENTIAL_MASK
from perdura.infra.runtime.sandbox.network_egress import host_configured_egress
from perdura.plugins.builtin.claude_code_provider.credentials import (
    CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR,
    ClaudeCodeCredentialResolver,
    resolve_claude_code_token,
)
from perdura.plugins.builtin.claude_code_provider.factories import (
    build_provider as build_claude_provider,
)
from perdura.plugins.builtin.claude_code_provider.search import (
    claude_code_search,
    claude_code_search_with_token,
    prepare_claude_code_search_route,
)
from perdura.plugins.builtin.litellm.sdk import ResponsesAPIResponse, litellm
from perdura.plugins.builtin.litellm.search import (
    litellm_anthropic_messages_search,
    litellm_chat_completions_search,
    litellm_responses_search,
    prepare_litellm_search_route,
)
from perdura.plugins.builtin.openai_codex_provider.credentials import (
    OPENAI_CODEX_AUTH_ENV_VAR,
    CodexCredentials,
    resolve_codex_credentials,
)
from perdura.plugins.builtin.openai_codex_provider.factories import (
    build_provider as build_codex_provider,
)
from perdura.plugins.builtin.openai_codex_provider.search import (
    openai_codex_search,
    openai_codex_search_with_credentials,
    prepare_openai_codex_search_route,
)
from pydantic import TypeAdapter


def _sse_data(payload: dict[str, object]) -> str:
    return f"data: {json.dumps(payload)}\n\n"


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ("openai_codex_provider", "claude_code_provider"))
async def test_prepared_subscription_uses_its_snapshot_and_can_resend_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv(OPENAI_CODEX_AUTH_ENV_VAR, "")
    monkeypatch.setenv(CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "")
    codex = provider == "openai_codex_provider"
    original_claude_resolve = ClaudeCodeCredentialResolver.resolve_access_token

    auth_file = tmp_path / (
        ".codex/auth.json" if codex else ".claude/.credentials.json"
    )
    auth_file.parent.mkdir(parents=True)

    def write_login(token: str, account: str) -> None:
        payload = (
            {"tokens": {"access_token": token, "account_id": account}}
            if codex
            else {"claudeAiOauth": {"accessToken": token}}
        )
        auth_file.write_text(json.dumps(payload))

    context = MagicMock(spec=PluginRuntimeContext)
    context.egress = host_configured_egress
    specification = (
        build_codex_provider(context) if codex else build_claude_provider(context)
    )
    capability = specification.capabilities[0]
    prepare = capability.search_credential_preparer
    prepare_route = capability.search_route_preparer
    assert prepare is not None
    assert prepare_route is not None
    config = ProviderModelMetadata(
        provider=capability.provider_name,
        model_name="search-model",
        api_base="https://subscription-peer.example/search",
    )
    route = prepare_route(config)
    first_token, second_token = "isolated-first-token", "isolated-second-token"
    write_login(first_token, "first-account")
    first = await prepare(config)
    write_login(second_token, "second-account")
    second = await prepare(config)
    renewed_token, renewed_account = "isolated-renewed-token", "renewed-account"
    write_login(renewed_token, renewed_account)
    carried: list[tuple[str, str | None]] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        carried.append(
            (
                request.headers["Authorization"],
                request.headers.get("ChatGPT-Account-Id"),
            )
        )
        return httpx.Response(
            403,
            request=request,
            json={
                "error": {"message": " ".join(value for value in carried[-1] if value)}
            },
        )

    def client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(refuse))

    module = importlib.import_module(f"perdura.plugins.builtin.{provider}.search")
    monkeypatch.setattr(module, "host_configured_client", client)
    request = ProviderSearchRequest(
        query="search",
        num_results=2,
        model=route.model,
        api_base=route.api_base,
        egress=host_configured_egress,
    )
    for reading, token, account in (
        (first, first_token, "first-account"),
        (second, second_token, "second-account"),
    ):
        assert token not in reading.mask.text(f"Bearer {token}")
        assert token not in repr(reading)
        if codex:
            assert account not in reading.mask.text(account)
            assert account not in repr(reading)
        with pytest.raises(ProviderSearchError) as caught:
            await reading.executor(request)
        assert caught.value.status_code == 403
        assert token not in str(caught.value)
        assert renewed_token not in str(caught.value)
        if codex:
            assert renewed_account not in str(caught.value)
    renewed = (f"Bearer {renewed_token}", renewed_account if codex else None)
    assert carried == [
        (f"Bearer {first_token}", "first-account" if codex else None),
        renewed,
        (f"Bearer {second_token}", "second-account" if codex else None),
        renewed,
    ]
    before = tuple(carried)
    with pytest.raises(ProviderSearchError):
        await first.executor(replace(request, api_base="https://substituted.invalid"))
    assert tuple(carried) == before
    for error_type in (httpx.ReadTimeout, httpx.ConnectError):
        transport_reading = await prepare(config)
        failures: list[httpx.TransportError] = []

        def broken(
            peer_request: httpx.Request,
            selected_error_type: type[httpx.TransportError] = error_type,
            selected_failures: list[httpx.TransportError] = failures,
        ) -> NoReturn:
            error = selected_error_type(
                f"Provider echoed {renewed_token}", request=peer_request
            )
            selected_failures.append(error)
            raise error

        def failing_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
            return httpx.AsyncClient(transport=httpx.MockTransport(broken))

        monkeypatch.setattr(module, "host_configured_client", failing_client)
        with pytest.raises(error_type) as transport_failure:
            await transport_reading.executor(request)
        assert transport_failure.value is failures[0]
        assert renewed_token not in transport_reading.mask.text(
            str(transport_failure.value)
        )
    source_reads: list[object] = []

    def forbidden_read(*args: object, **kwargs: object) -> NoReturn:
        source_reads.append(args)
        raise AssertionError(
            "Explicit auth file attempted default Host credential read"
        )

    if codex:
        monkeypatch.setattr(module, "resolve_codex_credentials", forbidden_read)
    else:
        credentials_module = importlib.import_module(
            f"perdura.plugins.builtin.{provider}.credentials"
        )
        monkeypatch.setattr(
            credentials_module.ClaudeCodeCredentialResolver,
            "resolve_access_token",
            forbidden_read,
        )
    explicit = config.model_copy(
        update={"args": {"auth_file": str(tmp_path / "explicit-private.json")}}
    )
    with pytest.raises(ProviderSearchError) as caught:
        await prepare(explicit)
    assert source_reads == []
    assert str(tmp_path) not in str(caught.value)
    if codex:
        monkeypatch.setattr(
            module, "resolve_codex_credentials", resolve_codex_credentials
        )
    else:
        monkeypatch.setattr(
            ClaudeCodeCredentialResolver,
            "resolve_access_token",
            original_claude_resolve,
        )
    auth_file.write_bytes(b"\xffprivate-malformed-login")
    with pytest.raises(ProviderSearchError) as malformed:
        await prepare(config)
    assert malformed.value.retryable is False
    assert str(tmp_path) not in str(malformed.value)
    assert "private-malformed-login" not in str(malformed.value)
    assert malformed.value.__cause__ is None


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ("responses", "openai", "anthropic"))
@pytest.mark.parametrize("source", ("model", "argument", "environment", "default"))
async def test_prepared_litellm_route_matches_the_actual_sdk_request(
    monkeypatch: pytest.MonkeyPatch, provider: str, source: str
) -> None:
    endpoint_variables = (
        "OPENAI_BASE_URL",
        "OPENAI_API_BASE",
        "ANTHROPIC_API_BASE",
        "ANTHROPIC_BASE_URL",
    )
    for name in endpoint_variables:
        if source == "default":
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, "https://ambient-environment.invalid")
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.setenv(name, "isolated-route-key")
    monkeypatch.setenv("LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX", "true")
    monkeypatch.setattr(litellm, "api_base", "https://ambient-sdk.invalid")
    configured_base = "https://route-peer.example/custom"
    if provider == "anthropic":
        configured_base += "/v1/messages"
    if source == "environment":
        own = "ANTHROPIC_API_BASE" if provider == "anthropic" else "OPENAI_BASE_URL"
        monkeypatch.setenv(own, configured_base)
    model_name = (
        "claude-sonnet-4-6"
        if provider == "anthropic"
        else "gpt-4o-search-preview"
        if provider == "openai"
        else "gpt-5.4"
    )
    configuration = ProviderModelMetadata(
        model_name=model_name,
        provider=provider,
        api_base=configured_base if source == "model" else None,
        args={"base_url": configured_base} if source == "argument" else {},
    )

    def forbidden_credential_discovery(*args: object, **kwargs: object) -> NoReturn:
        raise AssertionError("Route metadata invoked SDK credential discovery")

    with monkeypatch.context() as metadata:
        metadata.setattr(litellm, "get_llm_provider", forbidden_credential_discovery)
        metadata.setattr(litellm, "get_secret", forbidden_credential_discovery)
        route = prepare_litellm_search_route(configuration)
    own_host = "api.anthropic.com" if provider == "anthropic" else "api.openai.com"
    assert httpx.URL(route.endpoint_identity).host == (
        own_host if source == "default" else "route-peer.example"
    )
    monkeypatch.setattr(litellm, "api_base", "https://changed-global.invalid")
    for name in endpoint_variables:
        monkeypatch.setenv(name, "https://changed-environment.invalid")
    requests: list[httpx.Request] = []

    async def refused(_transport: object, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert str(request.url) == route.endpoint_identity
        payload = TypeAdapter(JsonObject).validate_json(request.content)
        assert payload["model"] == model_name
        return httpx.Response(
            403,
            request=request,
            json={
                "error": {
                    "message": "refused isolated-route-key",
                    "type": "permission_error",
                }
            },
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refused)
    aiohttp_transport = importlib.import_module(
        "litellm.llms.custom_httpx.aiohttp_transport"
    )
    monkeypatch.setattr(
        aiohttp_transport.LiteLLMAiohttpTransport, "handle_async_request", refused
    )
    executor = {
        "responses": litellm_responses_search,
        "openai": litellm_chat_completions_search,
        "anthropic": litellm_anthropic_messages_search,
    }[provider]
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        with pytest.raises(ProviderSearchError) as caught:
            await executor(
                ProviderSearchRequest(
                    query="route proof",
                    num_results=2,
                    model=route.model,
                    api_base=route.api_base,
                    api_key="isolated-route-key",
                    egress=host_configured_egress,
                )
            )
    assert requests, (
        f"SDK failed before the HTTP peer: {type(caught.value).__qualname__}: "
        f"{caught.value!r}; cause={caught.value.__cause__!r}"
    )
    assert "isolated-route-key" not in str(caught.value)


@pytest.mark.anyio
async def test_chat_model_without_search_support_is_refused_before_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "isolated-route-key")
    monkeypatch.setattr(litellm, "drop_params", False)
    configuration = ProviderModelMetadata(
        provider="openai",
        model_name="gpt-5.4",
        api_base="https://unsupported-chat-peer.example/v1",
    )
    route = prepare_litellm_search_route(configuration)
    requests: list[httpx.Request] = []

    async def unexpected_request(
        _transport: object, request: httpx.Request
    ) -> NoReturn:
        requests.append(request)
        raise AssertionError("Unsupported Chat search reached an HTTP route")

    monkeypatch.setattr(
        httpx.AsyncHTTPTransport, "handle_async_request", unexpected_request
    )
    aiohttp_transport = importlib.import_module(
        "litellm.llms.custom_httpx.aiohttp_transport"
    )
    monkeypatch.setattr(
        aiohttp_transport.LiteLLMAiohttpTransport,
        "handle_async_request",
        unexpected_request,
    )
    with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
        with pytest.raises(ProviderSearchError) as caught:
            await litellm_chat_completions_search(
                ProviderSearchRequest(
                    query="unsupported model search",
                    num_results=2,
                    model=route.model,
                    api_base=route.api_base,
                    api_key="isolated-route-key",
                    egress=host_configured_egress,
                )
            )
    assert caught.value.status_code == 400
    assert caught.value.retryable is False
    assert isinstance(caught.value.__cause__, litellm.UnsupportedParamsError)
    assert requests == []


@pytest.mark.anyio
@pytest.mark.parametrize("provider", ("openai_codex_provider", "claude_code_provider"))
@pytest.mark.parametrize("status", (401, 403))
@pytest.mark.parametrize("api_base", (None, "https://isolated-provider.test/custom"))
async def test_bounded_subscription_search_uses_only_the_selected_reading(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    status: int,
    api_base: str | None,
) -> None:
    credentials_module = importlib.import_module(
        f"perdura.plugins.builtin.{provider}.credentials"
    )
    search_module = importlib.import_module(
        f"perdura.plugins.builtin.{provider}.search"
    )
    token = "isolated-selected-search-token"
    account = "isolated-selected-search-account"
    auth_file = tmp_path / "selected-login.json"
    selected_codex: CodexCredentials | None = None
    selected_token: str | None = None
    if provider == "openai_codex_provider":
        monkeypatch.setenv(OPENAI_CODEX_AUTH_ENV_VAR, "")
        auth_file.write_text(
            json.dumps({"tokens": {"access_token": token, "account_id": account}})
        )
        selected_codex = resolve_codex_credentials(auth_file)
        assert selected_codex.access_token == token
        assert selected_codex.account_id == account
    else:
        monkeypatch.setenv(CLAUDE_CODE_OAUTH_TOKEN_ENV_VAR, "")
        auth_file.write_text(token)
        selected_token = resolve_claude_code_token(auth_file)
        assert selected_token == token
    # The bounded transport must not consult even this selected source again.
    auth_file.write_text("replacement-login-that-must-not-be-used")
    reads: list[tuple[object, ...]] = []

    def unexpected_read(*args: object, **kwargs: object) -> NoReturn:
        reads.append(args)
        raise AssertionError("Bounded search reopened a credential source")

    monkeypatch.setattr(
        credentials_module,
        "read_codex_auth_payload"
        if provider == "openai_codex_provider"
        else "read_claude_oauth_token_from_file",
        unexpected_read,
    )
    monkeypatch.setattr(
        search_module,
        "resolve_codex_credentials"
        if provider == "openai_codex_provider"
        else "resolve_claude_code_token",
        unexpected_read,
    )
    config = ProviderModelMetadata(
        model_name="search-model",
        provider=provider,
        api_base=api_base,
        args={"auth_file": str(auth_file)},
    )
    route = (
        prepare_openai_codex_search_route(config)
        if provider == "openai_codex_provider"
        else prepare_claude_code_search_route(config)
    )
    config.args["auth_file"] = str(tmp_path / "must-not-be-opened")
    carried: list[str] = []

    def refused(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == route.endpoint_identity
        assert json.loads(request.content)["model"] == route.model
        carried.append(request.headers["Authorization"])
        if provider == "openai_codex_provider":
            assert request.headers["ChatGPT-Account-Id"] == account
        return httpx.Response(
            status,
            request=request,
            json={"error": {"message": f"refused {token} {account}"}},
        )

    invalidated: list[str] = []
    client = httpx.AsyncClient(transport=httpx.MockTransport(refused))
    try:
        request = _request(
            monkeypatch,
            search_module.__name__,
            client,
            "query",
            2,
            model=route.model,
            api_base=route.api_base,
        )
        with pytest.raises(ProviderSearchError) as caught:
            if provider == "openai_codex_provider":
                assert selected_codex is not None
                await openai_codex_search_with_credentials(
                    request, credentials=selected_codex
                )
            else:
                assert selected_token is not None
                await claude_code_search_with_token(
                    request, token=selected_token, invalidate=invalidated.append
                )
    finally:
        await client.aclose()
    assert carried == [f"Bearer {token}"]
    assert reads == []
    assert token not in str(caught.value)
    if provider == "openai_codex_provider":
        assert account not in str(caught.value)
        assert invalidated == []
    else:
        assert invalidated == [token]


class _TerminalBoundedSSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks: tuple[bytes, ...]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        raise AssertionError("Codex search consumed SSE after its terminal event")

    async def aclose(self) -> None:
        self.closed = True


class _DeadlineCrossingSSEStream(httpx.AsyncByteStream):
    def __init__(self, first_chunk: bytes, expire_deadline: Callable[[], None]) -> None:
        self._first_chunk = first_chunk
        self._expire_deadline = expire_deadline

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self._first_chunk
        self._expire_deadline()
        # Deliver the scheduled timeout and its cancellation without elapsed time.
        await anyio.lowlevel.checkpoint()
        await anyio.lowlevel.checkpoint()
        yield _sse_data({"type": "response.completed"}).encode()

    async def aclose(self) -> None:
        return None


def _request(
    monkeypatch: pytest.MonkeyPatch,
    module_name: str,
    client: httpx.AsyncClient,
    query: str,
    num_results: int,
    *,
    deadline: LocalDeadline | None = None,
    model: str = "search-model",
    api_base: str | None = None,
) -> ProviderSearchRequest:
    monkeypatch.setattr(
        f"{module_name}.host_configured_client",
        lambda *_args, **_kwargs: client,
    )
    return ProviderSearchRequest(
        query=query,
        num_results=num_results,
        egress=host_configured_egress,
        deadline=deadline,
        model=model,
        api_base=api_base,
    )


class _AsyncEventStream:
    def __init__(self, events: tuple[object, ...]) -> None:
        self._events = events

    async def __aiter__(self) -> AsyncIterator[object]:
        for event in self._events:
            yield event


def _responses_source_event(*, title: str, url: str) -> dict[str, object]:
    return {
        "type": "response.completed",
        "response": {
            "output": [
                {
                    "type": "web_search_call",
                    "action": {
                        "sources": [{"title": title, "url": url}],
                    },
                }
            ]
        },
    }


def _chat_citation_event(*, title: str, url: str) -> dict[str, object]:
    return {
        "object": "chat.completion.chunk",
        "choices": [
            {
                "index": 0,
                "delta": {
                    "content": "answer",
                    "annotations": [
                        {
                            "type": "url_citation",
                            "url_citation": {"title": title, "url": url},
                        },
                        {
                            "type": "file_citation",
                            "url_citation": {"url": "ignored"},
                        },
                    ],
                },
            }
        ],
    }


def _anthropic_result_event() -> dict[str, object]:
    return {
        "type": "content_block_start",
        "content_block": {
            "type": "web_search_tool_result",
            "content": [
                {
                    "type": "web_search_result",
                    "title": "Python 3.13",
                    "url": "https://python.org/3.13",
                    "encrypted_content": "opaque",
                },
                {
                    "type": "web_search_result",
                    "title": "PEP",
                    "url": "https://peps",
                },
            ],
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "terminal_event",
    ("response.completed", "response.incomplete", "response.failed", "error"),
)
async def test_codex_search_stops_consuming_after_each_terminal_event(
    monkeypatch: pytest.MonkeyPatch,
    terminal_event: str,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    stream = _TerminalBoundedSSEStream(
        (
            _sse_data(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "web_search_call",
                        "action": {
                            "sources": [
                                {
                                    "title": "Result",
                                    "url": "https://result.example",
                                }
                            ]
                        },
                    },
                }
            ).encode(),
            _sse_data({"type": terminal_event}).encode(),
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        rows = await openai_codex_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.openai_codex_provider.search",
                client,
                "q",
                1,
            )
        )
    finally:
        await client.aclose()

    assert [(row.title, row.url) for row in rows] == [
        ("Result", "https://result.example")
    ]
    assert stream.closed is True


@pytest.mark.asyncio
async def test_codex_search_uses_one_absolute_request_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    monotonic_now = loop.time()
    deadline = LocalDeadline(monotonic_now + 1.0)
    monkeypatch.setattr(loop, "time", lambda: monotonic_now)

    def expire_deadline() -> None:
        nonlocal monotonic_now
        monotonic_now = deadline.monotonic_at + 1.0

    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    stream = _DeadlineCrossingSSEStream(
        _sse_data(
            {
                "type": "response.output_item.done",
                "item": {
                    "type": "web_search_call",
                    "action": {
                        "sources": [
                            {"title": "Result", "url": "https://result.example"}
                        ]
                    },
                },
            }
        ).encode(),
        expire_deadline=expire_deadline,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    observed_timeouts: list[float | None] = []

    def configured_client(*args: object, **kwargs: object) -> httpx.AsyncClient:
        raw_timeout = kwargs.get("timeout_seconds")
        observed_timeouts.append(
            float(raw_timeout) if isinstance(raw_timeout, int | float) else None
        )
        return client

    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.host_configured_client",
        configured_client,
    )
    try:
        with pytest.raises(TimeoutError):
            await openai_codex_search(
                ProviderSearchRequest(
                    query="q",
                    num_results=1,
                    egress=host_configured_egress,
                    deadline=deadline,
                    model="search-model",
                )
            )
    finally:
        await client.aclose()

    assert observed_timeouts == [1.0]


@pytest.mark.asyncio
async def test_codex_search_forces_search_and_requests_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        requests.append(payload)
        assert str(request.url) == "https://codex.example/backend-api/codex/responses"
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text=_sse_data(
                {
                    "type": "response.completed",
                    "response": {
                        "output": [
                            {
                                "type": "web_search_call",
                                "action": {
                                    "type": "search",
                                    "sources": [
                                        {
                                            "type": "url",
                                            "title": "BTC price",
                                            "url": "https://price.example/btc",
                                        }
                                    ],
                                },
                            }
                        ]
                    },
                }
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        rows = await openai_codex_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.openai_codex_provider.search",
                client,
                "BTC price",
                3,
                model="configured-codex-model",
                api_base="https://codex.example/backend-api/codex",
            )
        )
    finally:
        await client.aclose()

    assert requests == [
        {
            "model": "configured-codex-model",
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "BTC price"}],
                }
            ],
            "stream": True,
            "store": False,
            "tools": [{"type": "web_search"}],
            "tool_choice": "required",
            "include": ["web_search_call.results", "web_search_call.action.sources"],
        }
    ]
    assert [(row.title, row.url) for row in rows] == [
        ("BTC price", "https://price.example/btc")
    ]


@pytest.mark.asyncio
async def test_codex_search_default_api_base_matches_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text=_sse_data(
                _responses_source_event(title="Result", url="https://r.example")
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await openai_codex_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.openai_codex_provider.search",
                client,
                "q",
                1,
            )
        )
    finally:
        await client.aclose()

    assert urls == ["https://chatgpt.com/backend-api/codex/responses"]


@pytest.mark.asyncio
async def test_codex_search_empty_model_is_typed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderSearchError) as excinfo:
            await openai_codex_search(
                _request(
                    monkeypatch,
                    "perdura.plugins.builtin.openai_codex_provider.search",
                    client,
                    "q",
                    1,
                    model="",
                )
            )
    finally:
        await client.aclose()

    assert excinfo.value.retryable is False
    assert called is False


@pytest.mark.asyncio
async def test_responses_search_uses_effective_api_key_model_and_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[dict[str, object]] = []

    async def _fake_aresponses(**kwargs: object) -> _AsyncEventStream:
        captured.append(dict(kwargs))
        return _AsyncEventStream(
            (_responses_source_event(title="Result", url="https://result.example"),)
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.aresponses",
        _fake_aresponses,
    )
    rows = await litellm_responses_search(
        ProviderSearchRequest(
            query="latest docs",
            num_results=4,
            egress=host_configured_egress,
            model="gpt-5.4",
            api_base="https://search.example/v1/",
            api_key="global-placeholder",  # pragma: allowlist secret
        )
    )

    assert len(captured) == 1
    assert captured[0]["model"] == "gpt-5.4"
    assert captured[0]["api_base"] == "https://search.example/v1/"
    assert captured[0]["api_key"] == "global-placeholder"  # pragma: allowlist secret
    assert captured[0]["tools"] == [{"type": "web_search"}]
    assert captured[0]["tool_choice"] == "required"
    assert captured[0]["include"] == [
        "web_search_call.results",
        "web_search_call.action.sources",
    ]
    assert [(row.title, row.url) for row in rows] == [
        ("Result", "https://result.example")
    ]


@pytest.mark.asyncio
async def test_responses_search_parses_sources_from_a_non_sse_object(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_aresponses(**kwargs: object) -> dict[str, object]:
        del kwargs
        return {
            "output": [
                {
                    "type": "web_search_call",
                    "action": {
                        "sources": [
                            {
                                "title": "Object Result",
                                "url": "https://object.example",
                            }
                        ]
                    },
                }
            ]
        }

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.aresponses",
        _fake_aresponses,
    )
    rows = await litellm_responses_search(
        ProviderSearchRequest(
            query="q",
            num_results=1,
            egress=host_configured_egress,
            model="gpt-5.4",
            api_key="global-placeholder",  # pragma: allowlist secret
        )
    )

    assert [(row.title, row.url) for row in rows] == [
        ("Object Result", "https://object.example")
    ]


@pytest.mark.asyncio
async def test_responses_search_empty_model_is_typed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = False

    async def _fake_aresponses(**kwargs: object) -> _AsyncEventStream:
        nonlocal called
        called = True
        del kwargs
        return _AsyncEventStream(())

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.aresponses",
        _fake_aresponses,
    )
    with pytest.raises(ProviderSearchError) as excinfo:
        await litellm_responses_search(
            ProviderSearchRequest(
                query="q",
                num_results=1,
                egress=host_configured_egress,
                model="  ",
                api_key="global-placeholder",  # pragma: allowlist secret
            )
        )

    assert excinfo.value.retryable is False
    assert called is False


@pytest.mark.asyncio
async def test_responses_search_without_api_key_is_retryable() -> None:
    with pytest.raises(ProviderSearchError) as excinfo:
        await litellm_responses_search(
            ProviderSearchRequest(
                query="q",
                num_results=1,
                egress=host_configured_egress,
                model="gpt-5.4",
            )
        )

    assert excinfo.value.retryable is True


@pytest.mark.asyncio
async def test_responses_search_http_error_preserves_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StatusError(Exception):
        def __init__(self, status_code: int, message: str) -> None:
            super().__init__(message)
            self.status_code = status_code

    async def _fake_aresponses(**kwargs: object) -> _AsyncEventStream:
        del kwargs
        raise _StatusError(401, "invalid key")

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.aresponses",
        _fake_aresponses,
    )
    with pytest.raises(ProviderSearchError) as excinfo:
        await litellm_responses_search(
            ProviderSearchRequest(
                query="q",
                num_results=1,
                egress=host_configured_egress,
                model="gpt-5.4",
                api_key="bad",  # pragma: allowlist secret
            )
        )

    assert excinfo.value.status_code == 401
    assert excinfo.value.retryable is True


def _responses_payload(output: list[dict[str, object]]) -> dict[str, object]:
    return {
        "id": "resp_1",
        "object": "response",
        "created_at": 1,
        "status": "completed",
        "model": "gpt-5.4",
        "output": output,
        "parallel_tool_calls": True,
        "tool_choice": "required",
        "tools": [],
        "metadata": {},
    }


def _responses_search_call_item(*, title: str, url: str) -> dict[str, object]:
    return {
        "type": "web_search_call",
        "id": "ws_1",
        "status": "completed",
        "action": {
            "type": "search",
            "query": "q",
            "sources": [{"type": "url", "title": title, "url": url}],
        },
    }


def _responses_uncited_message_item() -> dict[str, object]:
    return {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "answer", "annotations": []}],
    }


def _responses_stream_events(
    output: list[dict[str, object]],
) -> tuple[dict[str, object], ...]:
    """The Responses SSE events an upstream sends for one finished response."""

    item_events: list[dict[str, object]] = []
    for index, item in enumerate(output):
        if item["type"] == "web_search_call":
            item_events.append(
                {
                    "type": "response.web_search_call.completed",
                    "item_id": item["id"],
                    "output_index": index,
                }
            )
        item_events.append(
            {"type": "response.output_item.done", "output_index": index, "item": item}
        )
    return (
        {
            "type": "response.created",
            "response": {
                **_responses_payload([]),
                "status": "in_progress",
            },
        },
        *item_events,
        {"type": "response.completed", "response": _responses_payload(output)},
    )


_RESULTS_INCLUDE = "web_search_call.results"
_SOURCES_INCLUDE = "web_search_call.action.sources"
# What the upstream puts in front of a result snippet: a citation marker
# wrapped in private-use characters, then a word-limit tag.
_SNIPPET_CONTROL_PREFIX = "citeturn0search1 [wordlim: 200] "
_SHORT_SNIPPET = "Published: last year; Python 3.14.0 is the newest major release."
_LONG_SNIPPET = " ".join(f"word{index}" for index in range(400))


def _responses_searched_output(*, with_results: bool) -> list[dict[str, object]]:
    """A hosted search's output items: the call, then the cited answer."""

    search_call: dict[str, object] = {
        "type": "web_search_call",
        "id": "ws_1",
        "status": "completed",
        "action": {
            "type": "search",
            "query": "q",
            "sources": [
                {"type": "url", "url": "https://docs.example/whatsnew"},
                {"type": "url", "url": "https://uncited.example/page"},
            ],
        },
    }
    if with_results:
        search_call["results"] = [
            {
                "type": "text_result",
                "title": "Release notes",
                "url": "https://release.example/3.14",
                "snippet": _SNIPPET_CONTROL_PREFIX + _SHORT_SNIPPET,
            },
            {
                "type": "text_result",
                "title": "What's new",
                "url": "https://docs.example/whatsnew",
                "snippet": _SNIPPET_CONTROL_PREFIX + _LONG_SNIPPET,
            },
            {
                "type": "text_result",
                "title": "No excerpt",
                "url": "https://bare.example/",
                "snippet": "",
            },
        ]
    message: dict[str, object] = {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [
            {
                "type": "output_text",
                "text": "answer",
                "annotations": [
                    {
                        "type": "url_citation",
                        "title": "What's new",
                        "url": "https://docs.example/whatsnew?utm_source=openai",
                        "start_index": 0,
                        "end_index": 1,
                    }
                ],
            }
        ],
    }
    return [search_call, message]


def _assert_result_rows(rows: tuple[ProviderSearchRow, ...]) -> None:
    """Rows built from upstream results: its order, a cleaned bounded snippet."""

    assert [(row.title, row.url) for row in rows] == [
        ("Release notes", "https://release.example/3.14"),
        ("What's new", "https://docs.example/whatsnew"),
        ("No excerpt", "https://bare.example/"),
    ]
    short, bounded, missing = (row.snippet for row in rows)
    assert short == _SHORT_SNIPPET
    assert bounded is not None
    kept_words = bounded[:-1].split()
    assert kept_words == _LONG_SNIPPET.split()[: len(kept_words)]
    assert 200 <= len(bounded) <= 301
    assert missing is None


def _assert_source_and_citation_rows(rows: tuple[ProviderSearchRow, ...]) -> None:
    """Rows built without upstream results: one per URL, titled by its citation."""

    assert [(row.title, row.url, row.snippet) for row in rows] == [
        ("What's new", "https://docs.example/whatsnew", None),
        ("", "https://uncited.example/page", None),
    ]


@dataclass
class _ResponsesOrigin:
    api_base: str
    requests: list[dict[str, object]] = field(default_factory=list)

    def includes(self) -> list[object]:
        return [request.get("include") for request in self.requests]


@contextmanager
def _responses_origin(
    events: tuple[dict[str, object], ...],
    *,
    refused_include: tuple[str, ...] = (),
) -> Iterator[_ResponsesOrigin]:
    """Serve a Responses SSE stream on loopback for the real litellm client.

    A request whose ``include`` names an entry of ``refused_include`` is
    answered HTTP 400, as an upstream that does not accept that entry would.
    """

    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()
    refusal = json.dumps(
        {"error": {"message": "refused", "type": "invalid_request_error"}}
    ).encode()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            request = json.loads(
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
            )
            origin.requests.append(request)
            refused = set(refused_include) & set(request.get("include") or ())
            payload, content_type = (
                (refusal, "application/json")
                if refused
                else (body, "text/event-stream")
            )
            self.send_response(400 if refused else 200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    origin = _ResponsesOrigin(
        api_base=f"http://127.0.0.1:{server.server_address[1]}/v1"
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield origin
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


def _litellm_responses_request(origin: _ResponsesOrigin) -> ProviderSearchRequest:
    return ProviderSearchRequest(
        query="latest docs",
        num_results=4,
        egress=host_configured_egress,
        model="gpt-5.4",
        api_base=origin.api_base,
        api_key="global-placeholder",  # pragma: allowlist secret
    )


@pytest.mark.asyncio
async def test_responses_search_reads_rows_from_a_litellm_event_stream() -> None:
    """The executor reads the events litellm's own Responses client yields."""

    output = [_responses_search_call_item(title="Result", url="https://result.example")]

    with _responses_origin(_responses_stream_events(output)) as origin:
        rows = await litellm_responses_search(_litellm_responses_request(origin))

    assert {(row.title, row.url) for row in rows} == {
        ("Result", "https://result.example")
    }


@pytest.mark.asyncio
async def test_responses_search_builds_rows_from_upstream_results() -> None:
    events = _responses_stream_events(_responses_searched_output(with_results=True))

    with _responses_origin(events) as origin:
        rows = await litellm_responses_search(_litellm_responses_request(origin))

    assert origin.includes() == [[_RESULTS_INCLUDE, _SOURCES_INCLUDE]]
    _assert_result_rows(rows)


@pytest.mark.asyncio
async def test_responses_search_without_upstream_results_uses_sources_and_citations() -> (
    None
):
    events = _responses_stream_events(_responses_searched_output(with_results=False))

    with _responses_origin(events) as origin:
        rows = await litellm_responses_search(_litellm_responses_request(origin))

    _assert_source_and_citation_rows(rows)


@pytest.mark.asyncio
async def test_responses_search_asks_once_more_when_the_results_include_is_refused() -> (
    None
):
    events = _responses_stream_events(_responses_searched_output(with_results=False))

    with _responses_origin(events, refused_include=(_RESULTS_INCLUDE,)) as origin:
        rows = await litellm_responses_search(_litellm_responses_request(origin))

    assert origin.includes() == [
        [_RESULTS_INCLUDE, _SOURCES_INCLUDE],
        [_SOURCES_INCLUDE],
    ]
    _assert_source_and_citation_rows(rows)


@pytest.mark.asyncio
async def test_responses_search_refused_twice_states_the_refusal() -> None:
    with (
        _responses_origin(
            (), refused_include=(_RESULTS_INCLUDE, _SOURCES_INCLUDE)
        ) as origin,
        pytest.raises(ProviderSearchError) as excinfo,
    ):
        await litellm_responses_search(_litellm_responses_request(origin))

    assert len(origin.requests) == 2
    assert excinfo.value.status_code == 400
    assert excinfo.value.upstream_error is not None
    assert excinfo.value.upstream_error.status == 400


@pytest.mark.asyncio
async def test_responses_search_without_results_in_a_finished_litellm_stream_is_not_a_refusal() -> (
    None
):
    with (
        _responses_origin(
            _responses_stream_events([_responses_uncited_message_item()])
        ) as origin,
        pytest.raises(ProviderSearchError) as excinfo,
    ):
        await litellm_responses_search(_litellm_responses_request(origin))

    assert excinfo.value.retryable is True
    assert excinfo.value.status_code is None


def _codex_search_client(
    monkeypatch: pytest.MonkeyPatch,
    output: list[dict[str, object]],
    *,
    refused_include: tuple[str, ...] = (),
) -> tuple[httpx.AsyncClient, list[object]]:
    """A Codex upstream that streams ``output`` and refuses the named includes."""

    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    includes: list[object] = []

    def handler(request: httpx.Request) -> httpx.Response:
        include = json.loads(request.content.decode("utf-8")).get("include")
        includes.append(include)
        if set(refused_include) & set(include or ()):
            return httpx.Response(400, request=request, json={"error": "refused"})
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text="".join(
                _sse_data(event) for event in _responses_stream_events(output)
            ),
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), includes


async def _codex_search(
    monkeypatch: pytest.MonkeyPatch, client: httpx.AsyncClient
) -> tuple[ProviderSearchRow, ...]:
    try:
        return await openai_codex_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.openai_codex_provider.search",
                client,
                "latest docs",
                4,
            )
        )
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_codex_search_builds_rows_from_upstream_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, includes = _codex_search_client(
        monkeypatch, _responses_searched_output(with_results=True)
    )

    rows = await _codex_search(monkeypatch, client)

    assert includes == [[_RESULTS_INCLUDE, _SOURCES_INCLUDE]]
    _assert_result_rows(rows)


@pytest.mark.asyncio
async def test_codex_search_without_upstream_results_uses_sources_and_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _includes = _codex_search_client(
        monkeypatch, _responses_searched_output(with_results=False)
    )

    _assert_source_and_citation_rows(await _codex_search(monkeypatch, client))


@pytest.mark.asyncio
async def test_codex_search_asks_once_more_when_the_results_include_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, includes = _codex_search_client(
        monkeypatch,
        _responses_searched_output(with_results=False),
        refused_include=(_RESULTS_INCLUDE,),
    )

    rows = await _codex_search(monkeypatch, client)

    assert includes == [[_RESULTS_INCLUDE, _SOURCES_INCLUDE], [_SOURCES_INCLUDE]]
    _assert_source_and_citation_rows(rows)


@pytest.mark.asyncio
async def test_codex_search_refused_twice_states_the_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, includes = _codex_search_client(
        monkeypatch, [], refused_include=(_RESULTS_INCLUDE, _SOURCES_INCLUDE)
    )

    with pytest.raises(ProviderSearchError) as excinfo:
        await _codex_search(monkeypatch, client)

    assert len(includes) == 2
    assert excinfo.value.status_code == 400
    assert excinfo.value.upstream_error is not None
    assert excinfo.value.upstream_error.status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("as_terminal_event", (False, True))
async def test_responses_search_reads_rows_from_a_litellm_response_object(
    monkeypatch: pytest.MonkeyPatch,
    as_terminal_event: bool,
) -> None:
    """A non-streamed litellm result is read whole or as its terminal event."""

    # Imported by name so litellm itself is first imported by the plugin's sdk.
    event_types = importlib.import_module("litellm.types.llms.openai")
    response = ResponsesAPIResponse(
        **_responses_payload(
            [_responses_search_call_item(title="Object", url="https://object.example")]
        )
    )
    result: object = (
        event_types.ResponseCompletedEvent(
            type=event_types.ResponsesAPIStreamEvents.RESPONSE_COMPLETED,
            response=response,
        )
        if as_terminal_event
        else response
    )

    async def _fake_aresponses(**kwargs: object) -> object:
        del kwargs
        return result

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.aresponses",
        _fake_aresponses,
    )
    rows = await litellm_responses_search(
        ProviderSearchRequest(
            query="q",
            num_results=1,
            egress=host_configured_egress,
            model="gpt-5.4",
            api_key="global-placeholder",  # pragma: allowlist secret
        )
    )

    assert {(row.title, row.url) for row in rows} == {
        ("Object", "https://object.example")
    }


@pytest.mark.asyncio
async def test_codex_search_empty_extraction_raises_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text=_sse_data(
                {
                    "type": "response.completed",
                    "response": {
                        "output": [
                            {
                                "type": "web_search_call",
                                "action": {"type": "search", "sources": []},
                            }
                        ]
                    },
                }
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderSearchError) as excinfo:
            await openai_codex_search(
                _request(
                    monkeypatch,
                    "perdura.plugins.builtin.openai_codex_provider.search",
                    client,
                    "BTC price",
                    2,
                )
            )
    finally:
        await client.aclose()

    assert excinfo.value.retryable is True


@pytest.mark.asyncio
async def test_codex_search_extracts_message_url_citations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text=_sse_data(
                {
                    "type": "response.output_item.done",
                    "item": {
                        "type": "message",
                        "content": [
                            {
                                "type": "output_text",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "title": "Result A",
                                        "url": "https://a.example",
                                    },
                                    {"type": "file_citation", "url": "ignored"},
                                ],
                            }
                        ],
                    },
                }
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        rows = await openai_codex_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.openai_codex_provider.search",
                client,
                "q",
                1,
            )
        )
    finally:
        await client.aclose()

    assert [(row.title, row.url) for row in rows] == [("Result A", "https://a.example")]


@pytest.mark.asyncio
async def test_codex_search_without_token_raises_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(access_token=None, account_id=None),
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200))
    )
    try:
        with pytest.raises(ProviderSearchError) as excinfo:
            await openai_codex_search(
                _request(
                    monkeypatch,
                    "perdura.plugins.builtin.openai_codex_provider.search",
                    client,
                    "q",
                    1,
                )
            )
    finally:
        await client.aclose()

    assert excinfo.value.retryable is True


@pytest.mark.asyncio
async def test_claude_search_extracts_web_search_result_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.resolve_claude_code_token",
        lambda: "claude-placeholder",
    )
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content.decode("utf-8")))
        assert str(request.url) == "https://claude.example/v1/messages"
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text=_sse_data(
                {
                    "type": "content_block_start",
                    "content_block": {
                        "type": "web_search_tool_result",
                        "content": [
                            {
                                "type": "web_search_result",
                                "title": "Python 3.13",
                                "url": "https://python.org/3.13",
                                "encrypted_content": "opaque",
                            },
                            {
                                "type": "web_search_result",
                                "title": "PEP",
                                "url": "https://peps",
                            },
                        ],
                    },
                }
            ),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        rows = await claude_code_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.claude_code_provider.search",
                client,
                "python",
                3,
                model="configured-claude-model",
                api_base="https://claude.example/v1/messages",
            )
        )
    finally:
        await client.aclose()

    assert requests[0]["model"] == "configured-claude-model"
    assert [(row.title, row.url) for row in rows] == [
        ("Python 3.13", "https://python.org/3.13"),
        ("PEP", "https://peps"),
    ]


@pytest.mark.asyncio
async def test_claude_search_default_api_base_is_anthropic_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.resolve_claude_code_token",
        lambda: "claude-placeholder",
    )
    urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text=_sse_data(_anthropic_result_event()),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await claude_code_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.claude_code_provider.search",
                client,
                "python",
                3,
            )
        )
    finally:
        await client.aclose()

    assert urls == ["https://api.anthropic.com/v1/messages"]


@pytest.mark.asyncio
async def test_claude_search_empty_model_is_typed_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.resolve_claude_code_token",
        lambda: "claude-placeholder",
    )
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(ProviderSearchError) as excinfo:
            await claude_code_search(
                _request(
                    monkeypatch,
                    "perdura.plugins.builtin.claude_code_provider.search",
                    client,
                    "q",
                    1,
                    model="   ",
                )
            )
    finally:
        await client.aclose()

    assert excinfo.value.retryable is False
    assert called is False


@pytest.mark.asyncio
async def test_chat_completions_search_carries_the_web_search_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WIRE-005: the Chat Completions executor issues that API's own
    web-search request through litellm.acompletion and collects the
    `url_citation` annotations it streams back."""

    captured: list[dict[str, object]] = []

    async def _fake_acompletion(**kwargs: object) -> _AsyncEventStream:
        captured.append(dict(kwargs))
        return _AsyncEventStream(
            (_chat_citation_event(title="Result A", url="https://a.example"),)
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.acompletion",
        _fake_acompletion,
    )
    rows = await litellm_chat_completions_search(
        ProviderSearchRequest(
            query="latest docs",
            num_results=3,
            egress=host_configured_egress,
            model="gpt-5.4",
            api_base="https://gateway.example/v1/",
            api_key="global-placeholder",  # pragma: allowlist secret
        )
    )

    assert len(captured) == 1
    assert captured[0]["model"] == "gpt-5.4"
    assert captured[0]["api_base"] == "https://gateway.example/v1/"
    assert captured[0]["api_key"] == "global-placeholder"  # pragma: allowlist secret
    assert captured[0]["messages"] == [{"role": "user", "content": "latest docs"}]
    assert captured[0]["web_search_options"] == {}
    assert captured[0]["stream"] is True
    assert [(row.title, row.url) for row in rows] == [("Result A", "https://a.example")]


@pytest.mark.asyncio
async def test_chat_completions_search_reads_whole_message_annotations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A chunk carrying a whole assistant message rather than a delta is read
    by the same collector."""

    async def _fake_acompletion(**kwargs: object) -> _AsyncEventStream:
        del kwargs
        return _AsyncEventStream(
            (
                {
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "message": {
                                "role": "assistant",
                                "annotations": [
                                    {
                                        "type": "url_citation",
                                        "url_citation": {
                                            "title": "Result B",
                                            "url": "https://b.example",
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                },
            )
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.acompletion",
        _fake_acompletion,
    )
    rows = await litellm_chat_completions_search(
        ProviderSearchRequest(
            query="q",
            num_results=1,
            egress=host_configured_egress,
            model="gpt-5.4",
            api_key="global-placeholder",  # pragma: allowlist secret
        )
    )

    assert [(row.title, row.url) for row in rows] == [("Result B", "https://b.example")]


@pytest.mark.asyncio
async def test_chat_completions_search_without_citations_raises_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WIRE-005/WIRE-007: an endpoint that answers without serving the search
    request fails through the ordinary provider-failure path; nothing here
    probes for support or falls back to another protocol."""

    async def _fake_acompletion(**kwargs: object) -> _AsyncEventStream:
        del kwargs
        return _AsyncEventStream(
            (
                {
                    "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"content": "no search"}}],
                },
            )
        )

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.acompletion",
        _fake_acompletion,
    )
    with pytest.raises(ProviderSearchError) as excinfo:
        await litellm_chat_completions_search(
            ProviderSearchRequest(
                query="q",
                num_results=1,
                egress=host_configured_egress,
                model="gpt-5.4",
                api_key="global-placeholder",  # pragma: allowlist secret
            )
        )

    assert excinfo.value.retryable is True


@pytest.mark.asyncio
async def test_chat_completions_search_http_error_preserves_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StatusError(Exception):
        def __init__(self, status_code: int, message: str) -> None:
            super().__init__(message)
            self.status_code = status_code

    async def _fake_acompletion(**kwargs: object) -> _AsyncEventStream:
        del kwargs
        raise _StatusError(400, "unsupported parameter")

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.acompletion",
        _fake_acompletion,
    )
    with pytest.raises(ProviderSearchError) as excinfo:
        await litellm_chat_completions_search(
            ProviderSearchRequest(
                query="q",
                num_results=1,
                egress=host_configured_egress,
                model="gpt-5.4",
                api_key="global-placeholder",  # pragma: allowlist secret
            )
        )

    assert excinfo.value.status_code == 400


@pytest.mark.asyncio
async def test_anthropic_messages_search_authorizes_with_the_configured_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """WIRE-006: the API-key Anthropic Messages route. It differs from the
    Claude Code route only in how it authorizes -- an API key on the LiteLLM
    client instead of a subscription token -- and reads the identical
    recorded payload shape through the same collector."""

    captured: list[dict[str, object]] = []

    async def _fake_acompletion(**kwargs: object) -> _AsyncEventStream:
        captured.append(dict(kwargs))
        return _AsyncEventStream((_anthropic_result_event(),))

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.acompletion",
        _fake_acompletion,
    )
    rows = await litellm_anthropic_messages_search(
        ProviderSearchRequest(
            query="python",
            num_results=3,
            egress=host_configured_egress,
            model="claude-sonnet-4-6",
            api_base="https://gateway.example/v1",
            api_key="anthropic-placeholder",  # pragma: allowlist secret
        )
    )

    assert len(captured) == 1
    assert captured[0]["model"] == "claude-sonnet-4-6"
    assert captured[0]["api_base"] == "https://gateway.example/v1"
    assert captured[0]["api_key"] == "anthropic-placeholder"  # pragma: allowlist secret
    assert captured[0]["tools"] == [
        {"type": "web_search_20250305", "name": "web_search", "max_uses": 1}
    ]
    assert [(row.title, row.url) for row in rows] == [
        ("Python 3.13", "https://python.org/3.13"),
        ("PEP", "https://peps"),
    ]


@pytest.mark.asyncio
async def test_anthropic_messages_search_without_api_key_is_retryable() -> None:
    with pytest.raises(ProviderSearchError) as excinfo:
        await litellm_anthropic_messages_search(
            ProviderSearchRequest(
                query="q",
                num_results=1,
                egress=host_configured_egress,
                model="claude-sonnet-4-6",
            )
        )

    assert excinfo.value.retryable is True


@pytest.mark.asyncio
async def test_claude_search_without_token_raises_retryable_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.resolve_claude_code_token",
        lambda: None,
    )
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200))
    )
    try:
        with pytest.raises(ProviderSearchError) as excinfo:
            await claude_code_search(
                _request(
                    monkeypatch,
                    "perdura.plugins.builtin.claude_code_provider.search",
                    client,
                    "q",
                    1,
                )
            )
    finally:
        await client.aclose()

    assert excinfo.value.retryable is True


# --- A search returns at its first results ---------------------------------
#
# Each scripted upstream is split where the first completed hosted search call
# has yielded rows: ``head`` ends with that event and ``withheld`` is the rest
# of the model's response -- another search and the answer nobody reads.

_FIRST_ROWS = [
    ("First A", "https://first.example/a"),
    ("First B", "https://b.example/"),
]
_SECOND_ROWS = [("Second A", "https://second.example/a")]


@dataclass(frozen=True)
class _ScriptedSearch:
    head: tuple[dict[str, object], ...]
    withheld: tuple[dict[str, object], ...]
    expected: list[tuple[str, str]]


class _RecordingSSEStream(httpx.AsyncByteStream):
    """An upstream body that records how far it was read and that it was closed."""

    def __init__(self, events: tuple[dict[str, object], ...]) -> None:
        self._chunks = tuple(_sse_data(event).encode() for event in events)
        self.events_read = 0
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            self.events_read += 1
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _responses_results_call(
    call_id: str, rows: list[tuple[str, str]]
) -> dict[str, object]:
    return {
        "type": "web_search_call",
        "id": call_id,
        "status": "completed",
        "action": {
            "type": "search",
            "query": "q",
            "sources": [{"type": "url", "url": url} for _title, url in rows],
        },
        "results": [
            {"type": "text_result", "title": title, "url": url, "snippet": "excerpt"}
            for title, url in rows
        ],
    }


def _responses_open_page_call(call_id: str) -> dict[str, object]:
    return {
        "type": "web_search_call",
        "id": call_id,
        "status": "completed",
        "action": {"type": "open_page", "url": "https://opened.example/"},
    }


def _responses_script(*, rowless_first: bool) -> _ScriptedSearch:
    """A Responses stream cut after the first search call that carries results."""

    calls = [
        *([_responses_open_page_call("ws_0")] if rowless_first else []),
        _responses_results_call("ws_1", _FIRST_ROWS),
        _responses_results_call("ws_2", _SECOND_ROWS),
    ]
    events = _responses_stream_events([*calls, _responses_uncited_message_item()])
    first_results_at = next(
        index
        for index, event in enumerate(events)
        if event["type"] == "response.output_item.done"
        and event["item"] is calls[1 if rowless_first else 0]
    )
    return _ScriptedSearch(
        head=events[: first_results_at + 1],
        withheld=events[first_results_at + 1 :],
        expected=_FIRST_ROWS,
    )


def _anthropic_search_blocks(
    index: int, rows: list[tuple[str, str]]
) -> tuple[dict[str, object], ...]:
    """The Anthropic Messages events of one hosted search and its result block."""

    tool_use_id = f"srvtoolu_{index}"
    return (
        {
            "type": "content_block_start",
            "index": index,
            "content_block": {
                "type": "server_tool_use",
                "id": tool_use_id,
                "name": "web_search",
                "input": {},
            },
        },
        {
            "type": "content_block_delta",
            "index": index,
            "delta": {"type": "input_json_delta", "partial_json": '{"query": "q"}'},
        },
        {"type": "content_block_stop", "index": index},
        {
            "type": "content_block_start",
            "index": index + 1,
            "content_block": {
                "type": "web_search_tool_result",
                "tool_use_id": tool_use_id,
                "content": [
                    {
                        "type": "web_search_result",
                        "title": title,
                        "url": url,
                        "encrypted_content": "opaque",
                        "page_age": None,
                    }
                    for title, url in rows
                ],
            },
        },
    )


def _anthropic_script(*, rowless_first: bool) -> _ScriptedSearch:
    """An Anthropic Messages stream cut after the first result block with rows."""

    opening = (
        {
            "type": "message_start",
            "message": {
                "id": "msg_1",
                "type": "message",
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "content": [],
                "stop_reason": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        },
    )
    rowless = (
        (*_anthropic_search_blocks(0, []), {"type": "content_block_stop", "index": 1})
        if rowless_first
        else ()
    )
    first = _anthropic_search_blocks(2, _FIRST_ROWS)
    return _ScriptedSearch(
        head=(*opening, *rowless, *first),
        withheld=(
            {"type": "content_block_stop", "index": 3},
            *_anthropic_search_blocks(4, _SECOND_ROWS),
            {"type": "content_block_stop", "index": 5},
            {
                "type": "content_block_start",
                "index": 6,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 6,
                "delta": {"type": "text_delta", "text": "answer"},
            },
            {"type": "content_block_stop", "index": 6},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                "usage": {"output_tokens": 5},
            },
            {"type": "message_stop"},
        ),
        expected=_FIRST_ROWS,
    )


def _recorded_client(stream: _RecordingSSEStream) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        )

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
@pytest.mark.parametrize("rowless_first", (False, True))
async def test_codex_search_returns_at_its_first_results_and_reads_no_further(
    monkeypatch: pytest.MonkeyPatch,
    rowless_first: bool,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    script = _responses_script(rowless_first=rowless_first)
    stream = _RecordingSSEStream((*script.head, *script.withheld))

    rows = await _codex_search(monkeypatch, _recorded_client(stream))

    assert [(row.title, row.url) for row in rows] == script.expected
    assert [row.snippet for row in rows] == ["excerpt"] * len(script.expected)
    assert stream.events_read == len(script.head)
    assert stream.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("rowless_first", (False, True))
async def test_claude_search_returns_at_its_first_results_and_reads_no_further(
    monkeypatch: pytest.MonkeyPatch,
    rowless_first: bool,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.resolve_claude_code_token",
        lambda: "claude-placeholder",
    )
    script = _anthropic_script(rowless_first=rowless_first)
    stream = _RecordingSSEStream((*script.head, *script.withheld))
    client = _recorded_client(stream)

    try:
        rows = await claude_code_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.claude_code_provider.search",
                client,
                "q",
                4,
            )
        )
    finally:
        await client.aclose()

    assert [(row.title, row.url) for row in rows] == script.expected
    assert stream.events_read == len(script.head)
    assert stream.closed is True


@pytest.mark.asyncio
async def test_codex_search_whose_calls_carry_no_results_reads_to_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source is titled by the final message's citation, so nothing is cut."""

    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token="codex-placeholder", account_id=None
        ),
    )
    events = _responses_stream_events(_responses_searched_output(with_results=False))
    stream = _RecordingSSEStream(events)

    rows = await _codex_search(monkeypatch, _recorded_client(stream))

    _assert_source_and_citation_rows(rows)
    assert stream.events_read == len(events)


@pytest.mark.asyncio
async def test_claude_search_allows_one_search_whatever_the_result_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.claude_code_provider.search.resolve_claude_code_token",
        lambda: "claude-placeholder",
    )
    requests: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            request=request,
            headers={"content-type": "text/event-stream"},
            text=_sse_data(_anthropic_result_event()),
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        await claude_code_search(
            _request(
                monkeypatch,
                "perdura.plugins.builtin.claude_code_provider.search",
                client,
                "python",
                7,
            )
        )
    finally:
        await client.aclose()

    tools = TypeAdapter(list[JsonObject]).validate_python(requests[0]["tools"])
    assert [tool["max_uses"] for tool in tools] == [1]


@dataclass
class _WithholdingOrigin:
    api_base: str
    requests: list[dict[str, object]] = field(default_factory=list)
    client_hung_up: threading.Event = field(default_factory=threading.Event)
    released: threading.Event = field(default_factory=threading.Event)


@contextmanager
def _withholding_origin(
    head: tuple[dict[str, object], ...], *, path_prefix: str
) -> Iterator[_WithholdingOrigin]:
    """Serve ``head`` as SSE on loopback, then send nothing more.

    The rest of the response is never written. The handler holds the
    connection open until the client hangs up, and records that it did.
    """

    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in head
    ).encode()

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            origin.requests.append(
                json.loads(
                    self.rfile.read(int(self.headers.get("Content-Length") or 0))
                )
            )
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
            while not origin.released.is_set():
                readable, _, _ = select.select([self.connection], [], [], 0.02)
                if readable and not self.connection.recv(1, socket.MSG_PEEK):
                    origin.client_hung_up.set()
                    return

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    origin = _WithholdingOrigin(
        api_base=f"http://127.0.0.1:{server.server_address[1]}{path_prefix}"
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield origin
    finally:
        origin.released.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


async def _hung_up(origin: _WithholdingOrigin) -> bool:
    return await anyio.to_thread.run_sync(
        origin.client_hung_up.wait, RUNTIME_OBSERVATION_BUDGET_SECONDS
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("rowless_first", (False, True))
async def test_responses_search_returns_at_its_first_results_and_hangs_up(
    rowless_first: bool,
) -> None:
    """Through litellm's own Responses client: the rest is never sent."""

    script = _responses_script(rowless_first=rowless_first)

    with _withholding_origin(script.head, path_prefix="/v1") as origin:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            rows = await litellm_responses_search(
                ProviderSearchRequest(
                    query="latest docs",
                    num_results=4,
                    egress=host_configured_egress,
                    model="gpt-5.4",
                    api_base=origin.api_base,
                    api_key="global-placeholder",  # pragma: allowlist secret
                )
            )
        hung_up = await _hung_up(origin)

    assert [(row.title, row.url) for row in rows] == script.expected
    assert hung_up is True


@pytest.mark.asyncio
@pytest.mark.parametrize("rowless_first", (False, True))
async def test_anthropic_messages_search_returns_at_its_first_results_and_hangs_up(
    rowless_first: bool,
) -> None:
    """Through litellm's own Anthropic client: the rest is never sent."""

    script = _anthropic_script(rowless_first=rowless_first)

    with _withholding_origin(script.head, path_prefix="") as origin:
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            rows = await litellm_anthropic_messages_search(
                ProviderSearchRequest(
                    query="latest docs",
                    num_results=4,
                    egress=host_configured_egress,
                    model="claude-sonnet-4-6",
                    api_base=origin.api_base,
                    api_key="anthropic-placeholder",  # pragma: allowlist secret
                )
            )
        hung_up = await _hung_up(origin)

    assert [(row.title, row.url) for row in rows] == script.expected
    tools = TypeAdapter(list[JsonObject]).validate_python(origin.requests[0]["tools"])
    assert [tool["max_uses"] for tool in tools] == [1]
    assert hung_up is True


@pytest.mark.asyncio
async def test_anthropic_messages_search_reads_rows_from_a_finished_litellm_stream() -> (
    None
):
    """litellm hands a result block over on its own chunk, not as the wire event."""

    script = _anthropic_script(rowless_first=False)

    with _responses_origin((*script.head, *script.withheld)) as origin:
        rows = await litellm_anthropic_messages_search(
            ProviderSearchRequest(
                query="latest docs",
                num_results=4,
                egress=host_configured_egress,
                model="claude-sonnet-4-6",
                api_base=origin.api_base.removesuffix("/v1"),
                api_key="anthropic-placeholder",  # pragma: allowlist secret
            )
        )

    assert [(row.title, row.url) for row in rows] == script.expected


class _RecordingEventStream:
    """A litellm-shaped event stream that records how far it was read."""

    def __init__(self, events: tuple[object, ...]) -> None:
        self._events = events
        self.events_read = 0

    def __aiter__(self) -> _RecordingEventStream:
        return self

    async def __anext__(self) -> object:
        if self.events_read == len(self._events):
            raise StopAsyncIteration
        self.events_read += 1
        return self._events[self.events_read - 1]


@pytest.mark.asyncio
async def test_chat_completions_search_reads_every_citation_to_the_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Citations ride on the answer text, so there is no earlier point to stop."""

    stream = _RecordingEventStream(
        (
            _chat_citation_event(title="Result A", url="https://a.example"),
            _chat_citation_event(title="Result B", url="https://b.example"),
            {
                "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        )
    )

    async def _fake_acompletion(**kwargs: object) -> _RecordingEventStream:
        del kwargs
        return stream

    monkeypatch.setattr(
        "perdura.plugins.builtin.litellm.sdk.litellm.acompletion",
        _fake_acompletion,
    )
    rows = await litellm_chat_completions_search(
        ProviderSearchRequest(
            query="q",
            num_results=5,
            egress=host_configured_egress,
            model="gpt-5.4",
            api_key="global-placeholder",  # pragma: allowlist secret
        )
    )

    assert [(row.title, row.url) for row in rows] == [
        ("Result A", "https://a.example"),
        ("Result B", "https://b.example"),
    ]
    assert stream.events_read == 3


# What a Codex search request carries and the Agent must never be shown.
_CODEX_SEARCH_TOKEN = "codex-search-access-token-0123456789"  # pragma: allowlist secret
_CODEX_SEARCH_ACCOUNT = "acct-0123456789abcdef"


@pytest.mark.asyncio
async def test_a_codex_search_refusal_echoing_what_the_request_carried_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "perdura.plugins.builtin.openai_codex_provider.search.resolve_codex_credentials",
        lambda _auth_file: CodexCredentials(
            access_token=_CODEX_SEARCH_TOKEN, account_id=_CODEX_SEARCH_ACCOUNT
        ),
    )

    def echo_the_request(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            request=request,
            json={
                "error": {
                    "message": (
                        f"{request.headers['Authorization']} is not allowed for "
                        f"{request.headers['ChatGPT-Account-Id']}"
                    )
                }
            },
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(echo_the_request))
    with pytest.raises(ProviderSearchError) as excinfo:
        await _codex_search(monkeypatch, client)

    stated = excinfo.value.upstream_error
    assert stated is not None
    shown_to_the_agent = stated.message + str(excinfo.value)
    assert stated.message.count(CREDENTIAL_MASK) == 2
    assert _CODEX_SEARCH_TOKEN not in shown_to_the_agent
    assert _CODEX_SEARCH_ACCOUNT not in shown_to_the_agent
