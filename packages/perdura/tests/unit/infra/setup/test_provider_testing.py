from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Sequence
from functools import partial

import anyio
import httpx
import pytest
from helpers.held_loop_clock import HeldLoopClock, held_loop_clock
from helpers.network_egress import configured_transport_egress
from helpers.runtime_budgets import RUNTIME_OBSERVATION_BUDGET_SECONDS
from perdura.abi.json import JsonValue
from perdura.abi.observability import InterruptedCallReason
from perdura.abi.plugin.ownership import INSTANCE_CONTRIBUTION_OWNER
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ProviderCapability,
    ProviderCredentialMode,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderInferenceConfig,
    ProviderModelConfig,
    ProviderSpec,
    UsageMetrics,
    WireProtocol,
)
from perdura.abi.plugin.provider_stream_liveness import ProviderStreamWait
from perdura.abi.plugin.upstream_error import UPSTREAM_ERROR_KEY, UpstreamErrorText
from perdura.app.config.experiment import ExperimentConfig
from perdura.app.plugin_host.provider_registry import ProviderRegistry
from perdura.app.plugin_host.registry import PluginRegistry
from perdura.contracts.config.models import (
    ModelEntryPatch,
    ModelEntryView,
    ModelSettingsView,
)
from perdura.contracts.dashboard.setup import (
    ProviderTestRequest,
    ProviderTestResponse,
)
from perdura.infra.setup.provider_testing import ProviderSmokeTester
from perdura.infra.telemetry.usage_file import OutsideCalls
from perdura.kernel.config import ExecutionConfig, RuntimeConfig
from perdura.kernel.execution.profile_config import ModelConfig, RetryConfig
from perdura.plugins.builtin.openai_codex_provider.service import build_codex_service
from returns.result import Failure, Result, Success


class _SilentProvider(ILLMService):
    """Takes a request and never answers it."""

    def __init__(self) -> None:
        self.asked = anyio.Event()

    async def complete(
        self, messages: Sequence[LLMMessage], **kwargs: object
    ) -> Result[ModelCompletion, ProviderError]:
        del messages, kwargs
        self.asked.set()
        await anyio.sleep_forever()
        raise AssertionError("unreachable")


class _StaticProvider(ILLMService):
    def __init__(
        self,
        result: Result[ModelCompletion, ProviderError],
        observed_idle_timeouts: list[float],
    ) -> None:
        self._result = result
        self._observed_idle_timeouts = observed_idle_timeouts

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        **kwargs: object,
    ) -> Result[ModelCompletion, ProviderError]:
        del messages
        idle_timeout = kwargs.get("stream_idle_timeout_seconds")
        if isinstance(idle_timeout, float):
            self._observed_idle_timeouts.append(idle_timeout)
        return self._result


def _tester(
    result: Result[ModelCompletion, ProviderError],
    *,
    login_hint: str = "",
    default_base_url: str | None = None,
    custom_base_url: bool = False,
    service: ILLMService | None = None,
    record_calls: Callable[[OutsideCalls], None] = lambda _made: None,
) -> tuple[ProviderSmokeTester, dict[str, ProviderModelConfig], list[float]]:
    provider_registry = ProviderRegistry()
    observed_models: dict[str, ProviderModelConfig] = {}
    observed_idle_timeouts: list[float] = []

    def build_provider(
        config: ProviderInferenceConfig,
        model_name: str,
    ) -> ILLMService:
        observed_models[model_name] = config.models[model_name]
        return service or _StaticProvider(result, observed_idle_timeouts)

    provider_registry.register(
        ProviderSpec(
            name="test-provider-spec",
            provider_names=("test-provider",),
            capabilities=(
                ProviderCapability(
                    provider_name="test-provider",
                    login_hint=login_hint,
                    debug_default_base_url=default_base_url,
                    supports_custom_base_url=custom_base_url,
                    wire_protocol=WireProtocol.OPENAI_CHAT_COMPLETIONS,
                ),
            ),
            factory=build_provider,
        ),
        owner="instance:instance:test-provider-spec:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    tester = ProviderSmokeTester(
        record_calls=record_calls,
        plugin_registry=PluginRegistry(provider_registry=provider_registry),
        inference_config_reader=lambda: ExperimentConfig(
            observation_window_ceiling=40,
            runtime=RuntimeConfig(
                execution=ExecutionConfig(runtime_operation_timeout_seconds=30.0)
            ),
            retry=RetryConfig(stream_idle_timeout_seconds=17.0),
            default_model_id="configured-model",
            models={
                "configured-model": ModelConfig(
                    model_name="configured-name",
                    provider="test-provider",
                    stream=False,
                    args={"existing": "configured"},
                )
            },
        ),
        read_secret_values=lambda: {},
    )
    return tester, observed_models, observed_idle_timeouts


def _codex_tester(transport: httpx.AsyncBaseTransport) -> ProviderSmokeTester:
    provider_registry = ProviderRegistry()
    provider_registry.register(
        ProviderSpec(
            name="openai-codex-test-origin",
            provider_names=("openai-codex",),
            capabilities=(
                ProviderCapability(
                    provider_name="openai-codex",
                    credential_mode=ProviderCredentialMode.LOCAL_SUBSCRIPTION,
                    requires_api_key=False,
                    accepts_auth_file=True,
                    supports_custom_base_url=True,
                    wire_protocol=WireProtocol.OPENAI_RESPONSES,
                ),
            ),
            factory=partial(
                build_codex_service,
                configured_transport_egress(transport),
            ),
        ),
        owner="instance:instance:openai-codex-test-origin:1.0.0",
        scope=INSTANCE_CONTRIBUTION_OWNER,
    )
    return ProviderSmokeTester(
        record_calls=lambda _made: None,
        plugin_registry=PluginRegistry(provider_registry=provider_registry),
        inference_config_reader=lambda: ExperimentConfig(
            observation_window_ceiling=40,
            runtime=RuntimeConfig(
                execution=ExecutionConfig(runtime_operation_timeout_seconds=30.0)
            ),
            default_model_id="configured-model",
            models={
                "configured-model": ModelConfig(
                    model_name="configured-model",
                    provider="openai-codex",
                    stream=False,
                )
            },
        ),
        read_secret_values=lambda: {},
    )


@pytest.mark.asyncio
async def test_provider_smoke_test_uses_the_production_codex_sse_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-codex-token")
    observed: list[tuple[str, dict[str, object], str | None]] = []

    async def respond(request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        payload = httpx.Response(200, content=body).json()
        observed.append(
            (
                str(request.url),
                payload,
                request.headers.get("authorization"),
            )
        )
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                "event: response.output_text.delta\n"
                'data: {"type":"response.output_text.delta","delta":"provider ready"}\n\n'
                "event: response.completed\n"
                'data: {"type":"response.completed","response":{"usage":{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n'
            ),
            request=request,
        )

    tester = _codex_tester(httpx.MockTransport(respond))
    response = await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="configured-model",
                model_name="gpt-5.5",
                protocol="openai-codex",
                api_base="https://codex.test/backend-api/codex",
                stream=True,
                reasoning_effort="high",
                args={"include": ["reasoning.encrypted_content"]},
            ),
        )
    )

    assert response.ok is True
    assert response.output == "provider ready"
    assert [(url, authorization) for url, _, authorization in observed] == [
        ("https://codex.test/backend-api/codex/responses", "Bearer test-codex-token")
    ]


_CODEX_EVENTS = (
    "event: response.reasoning_summary_text.delta\n"
    'data: {"type":"response.reasoning_summary_text.delta","delta":"thinking"}\n\n',
    "event: response.reasoning_summary_text.delta\n"
    'data: {"type":"response.reasoning_summary_text.delta","delta":" more"}\n\n',
    "event: response.output_text.delta\n"
    'data: {"type":"response.output_text.delta","delta":"provider ready"}\n\n',
    "event: response.completed\n"
    'data: {"type":"response.completed","response":{"usage":'
    '{"input_tokens":1,"output_tokens":2,"total_tokens":3}}}\n\n',
)


def _codex_streaming_entry() -> ProviderTestRequest:
    return ProviderTestRequest(
        model_entry=ModelEntryPatch(
            model_id="configured-model",
            model_name="gpt-5.5",
            protocol="openai-codex",
            api_base="https://codex.test/backend-api/codex",
            stream=True,
        ),
    )


def _silent_then(
    clock: HeldLoopClock, silence_seconds: float, events: Sequence[str]
) -> AsyncIterator[bytes]:
    """A reply body that keeps the loop clock silent before each event.

    Each silence moves the held loop clock, so every timer the test and the
    adapter armed sees that time pass and nothing waits on the wall clock.
    """

    async def body() -> AsyncIterator[bytes]:
        for event in events:
            clock.advance(silence_seconds)
            await asyncio.sleep(0)
            yield event.encode()

    return body()


@pytest.mark.asyncio
async def test_a_model_that_reasons_longer_than_any_one_wait_still_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-codex-token")
    gap = RetryConfig().stream_idle_timeout_seconds * 0.8

    with held_loop_clock() as clock:
        started = clock()

        async def respond(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=_silent_then(clock, gap, _CODEX_EVENTS),
                request=request,
            )

        response = await _codex_tester(httpx.MockTransport(respond)).test_provider(
            _codex_streaming_entry()
        )
        streamed_for = clock() - started

    assert response.ok is True, response.message
    assert response.output == "provider ready"
    # The whole reply took longer than one chunk wait several times over.
    assert streamed_for > 3 * RetryConfig().stream_idle_timeout_seconds


@pytest.mark.asyncio
async def test_a_provider_that_never_streams_a_chunk_times_out_on_the_first_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-codex-token")
    idle_limit = RetryConfig().stream_idle_timeout_seconds
    requests = 0

    with held_loop_clock() as clock:

        async def never_answers() -> AsyncIterator[bytes]:
            clock.advance(idle_limit + 1.0)
            await anyio.Event().wait()
            yield b""

        async def respond(request: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=never_answers(),
                request=request,
            )

        response = await _codex_tester(httpx.MockTransport(respond)).test_provider(
            _codex_streaming_entry()
        )

    assert response.ok is False
    assert response.error_code is ProviderErrorCode.TIMEOUT
    failure = response.model_failure
    assert failure is not None
    assert failure.timeout_wait is ProviderStreamWait.FIRST_CHUNK
    assert failure.timeout_seconds == idle_limit
    assert failure.elapsed_ms is not None
    assert failure.elapsed_ms >= idle_limit * 1000.0
    assert requests == 1


@pytest.mark.asyncio
async def test_provider_smoke_test_returns_codex_non_streaming_refusal_without_transport(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CODEX_ACCESS_TOKEN", "test-codex-token")
    transport_calls = 0

    async def must_not_send(request: httpx.Request) -> httpx.Response:
        nonlocal transport_calls
        transport_calls += 1
        raise AssertionError(
            f"unsupported stream=false reached transport: {request.url}"
        )

    response = await _codex_tester(httpx.MockTransport(must_not_send)).test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="configured-model",
                model_name="gpt-5.5",
                protocol="openai-codex",
                api_base="https://codex.test/backend-api/codex",
                stream=False,
            ),
        )
    )

    assert response.ok is False
    assert response.error_code is ProviderErrorCode.INVALID_CONFIGURATION
    assert transport_calls == 0


@pytest.mark.asyncio
async def test_provider_smoke_test_reads_model_completion() -> None:
    tester, observed_models, observed_idle_timeouts = _tester(
        Success(
            ModelCompletion(
                content="provider ready",
                usage=UsageMetrics(input_tokens=1, output_tokens=2, total_tokens=3),
                finish_reason="stop",
            )
        )
    )

    response = await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="configured-model",
                model_name="test-model",
                protocol="test-provider",
                stream=True,
                args={"test": "configured"},
                api_key="test-only-value",  # pragma: allowlist secret
            ),
        )
    )

    assert response.ok is True
    assert response.output == "provider ready"
    assert observed_models["configured-model"].stream is True
    assert observed_models["configured-model"].args == {"test": "configured"}
    assert observed_idle_timeouts == [17.0]


@pytest.mark.asyncio
async def test_provider_smoke_test_rejects_a_custom_base_url_the_protocol_does_not_support() -> (
    None
):
    """ACE-006: `test-provider`'s capability declares no `supports_custom_base_url`
    (defaults False), so a configured `api_base` must be rejected rather than
    silently forwarded and ignored."""
    tester, _, _ = _tester(
        Success(
            ModelCompletion(
                content="unreachable",
                usage=UsageMetrics(),
                finish_reason="stop",
            )
        )
    )

    response = await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="configured-model",
                model_name="test-model",
                protocol="test-provider",
                api_base="https://example.invalid",
                api_key="test-only-value",  # pragma: allowlist secret
            ),
        )
    )

    assert response.ok is False


@pytest.mark.asyncio
async def test_provider_smoke_test_accepts_the_providers_declared_canonical_base() -> (
    None
):
    tester, observed, _ = _tester(
        Success(
            ModelCompletion(content="hello", usage=UsageMetrics(), finish_reason="stop")
        ),
        default_base_url="https://provider.example/v1",
    )
    response = await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="canonical-model",
                model_name="test-model",
                protocol="test-provider",
                api_base="https://provider.example/v1",
                api_key="test-only-value",  # pragma: allowlist secret
            )
        )
    )
    assert response.ok is True
    assert response.output == "hello"
    assert response.request_url == "https://provider.example/v1/chat/completions"
    assert observed["canonical-model"].api_base == "https://provider.example/v1"


@pytest.mark.asyncio
async def test_saved_default_model_accepts_the_providers_declared_canonical_base() -> (
    None
):
    tester, _, _ = _tester(
        Success(
            ModelCompletion(content="hello", usage=UsageMetrics(), finish_reason="stop")
        ),
        default_base_url="https://provider.example/v1",
    )
    response = await tester.test_saved_default_model(
        ModelSettingsView(
            default_model_id="canonical-model",
            models=(
                ModelEntryView(
                    model_id="canonical-model",
                    model_name="test-model",
                    protocol="test-provider",
                    api_base="https://provider.example/v1",
                    api_key_ref="TEST_PROVIDER_KEY",  # pragma: allowlist secret
                ),
            ),
        ),
        temperature=0.0,
        secret_values={
            "TEST_PROVIDER_KEY": "test-only-value"
        },  # pragma: allowlist secret
    )
    assert response.ok is True
    assert response.model == "canonical-model"


@pytest.mark.asyncio
async def test_provider_smoke_test_renders_typed_provider_error() -> None:
    tester, _, _ = _tester(
        Failure(
            ProviderError(
                category=ProviderErrorCategory.AUTHENTICATION,
                code=ProviderErrorCode.AUTHENTICATION_FAILED,
                summary="Provider rejected credentials",
                location="StaticProvider.complete",
                context={"provider": "test-provider"},
            )
        ),
        login_hint="Run `test-provider login`, then retry.",
    )

    response = await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="configured-model",
                model_name="test-model",
                protocol="test-provider",
                api_key="test-only-value",  # pragma: allowlist secret
            ),
        )
    )

    assert response.ok is False
    assert response.error_code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert "code=authentication_failed" in response.message
    assert "location=StaticProvider.complete" in response.message


@pytest.mark.asyncio
async def test_a_rejected_key_names_the_credential_its_next_step_follows() -> None:
    tester, _, _ = _tester(
        Failure(
            ProviderError(
                category=ProviderErrorCategory.AUTHENTICATION,
                code=ProviderErrorCode.AUTHENTICATION_FAILED,
                summary="Provider rejected credentials",
                location="StaticProvider.complete",
                context={"provider": "test-provider"},
            )
        ),
    )

    response = await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="configured-model",
                model_name="test-model",
                protocol="test-provider",
                api_key="test-only-value",  # pragma: allowlist secret
            ),
        )
    )

    assert response.ok is False
    assert response.error_code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert response.credential_mode is ProviderCredentialMode.API_KEY


def _rejected(context: dict[str, JsonValue]) -> Failure[ProviderError]:
    return Failure(
        ProviderError(
            category=ProviderErrorCategory.CONFIGURATION,
            code=ProviderErrorCode.INVALID_CONFIGURATION,
            summary="Provider rejected the request",
            location="StaticProvider.complete",
            context=context,
        )
    )


async def _failed_test(
    result: Failure[ProviderError],
    *,
    api_base: str,
    api_key: str = "test-only-value",  # pragma: allowlist secret
) -> ProviderTestResponse:
    tester, _, _ = _tester(result, custom_base_url=True)
    return await tester.test_provider(
        ProviderTestRequest(
            model_entry=ModelEntryPatch(
                model_id="configured-model",
                model_name="test-model",
                protocol="test-provider",
                api_key=api_key,
                api_base=api_base,
            ),
        )
    )


@pytest.mark.asyncio
async def test_rejected_request_carries_status_provider_text_and_url() -> None:
    answer = UpstreamErrorText(
        message="no such model", status=404, code="model_not_found"
    )
    response = await _failed_test(
        _rejected({UPSTREAM_ERROR_KEY: answer.as_details()}),
        api_base="https://provider.example/v1",
    )

    failure = response.model_failure
    assert failure is not None
    assert failure.status == 404
    assert failure.upstream is not None
    assert "no such model" in failure.upstream
    assert failure.request_url == "https://provider.example/v1/chat/completions"


@pytest.mark.asyncio
async def test_failure_without_a_provider_answer_carries_the_url_only() -> None:
    response = await _failed_test(
        _rejected({}),
        api_base="https://provider.example/v1",
    )

    failure = response.model_failure
    assert failure is not None
    assert failure.status is None
    assert failure.upstream is None
    assert failure.request_url == "https://provider.example/v1/chat/completions"


@pytest.mark.asyncio
async def test_credential_in_the_provider_answer_or_url_is_masked() -> None:
    key = "sk-test-only-credential-value"  # pragma: allowlist secret
    answer = UpstreamErrorText(message=f"bad key {key}", status=401)
    response = await _failed_test(
        _rejected({UPSTREAM_ERROR_KEY: answer.as_details()}),
        api_base=f"https://provider.example/v1?key={key}",
        api_key=key,
    )

    failure = response.model_failure
    assert failure is not None
    assert key not in failure.model_dump_json()


@pytest.mark.anyio
async def test_a_model_test_left_before_its_answer_counts_one_unmeasured_call() -> None:
    made: list[OutsideCalls] = []
    silent = _SilentProvider()
    tester, _, _ = _tester(
        Success(
            ModelCompletion(content="", usage=UsageMetrics(), finish_reason="stop")
        ),
        service=silent,
        record_calls=made.append,
    )
    request = ProviderTestRequest(
        model_entry=ModelEntryPatch(
            model_id="tested",
            model_name="tested",
            protocol="test-provider",
            api_key="test-key",  # pragma: allowlist secret
        )
    )
    async with anyio.create_task_group() as leaving:
        leaving.start_soon(tester.test_provider, request)
        with anyio.fail_after(RUNTIME_OBSERVATION_BUDGET_SECONDS):
            await silent.asked.wait()
        leaving.cancel_scope.cancel()

    (one,) = made
    (call,) = one.calls
    assert (call.usage, call.failed, call.reason) == (
        None,
        True,
        InterruptedCallReason.INTERRUPTED,
    )
