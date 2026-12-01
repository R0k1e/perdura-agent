from __future__ import annotations

from collections.abc import AsyncGenerator, Sequence

import pytest
from helpers.config_service import build_test_runtime_config
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonValue
from perdura.abi.plugin.provider import (
    LLMMessage,
    ModelCompletion,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    ProviderModelConfig,
    UsageMetrics,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
)
from perdura.app.config.experiment import ExperimentConfig
from perdura.infra.runtime.inference.registry import project_provider_config
from perdura.infra.runtime.inference.reliability import SingleCallInferenceService
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.execution.profile_config import ModelConfig, RetryConfig
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.openai_codex_provider.credentials import CodexCredentials
from perdura.plugins.builtin.openai_codex_provider.service import (
    CodexResponsesEvent,
    CodexSubscriptionService,
)
from returns.result import Failure, Result, Success


class _StaticTokenProvider:
    def resolve_credentials(
        self, model_config: ProviderModelConfig
    ) -> CodexCredentials:
        del model_config
        return CodexCredentials(access_token="test-token")


class _FailThenCompleteResponsesClient:
    def __init__(
        self,
        transient_failures: int = 0,
        truncated_failures: int = 0,
    ) -> None:
        self._transient_failures = transient_failures
        self._truncated_failures = truncated_failures
        self.calls = 0
        self.timeouts: list[float] = []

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
        del url, access_token, account_id, payload, session_id
        self.calls += 1
        self.timeouts.append(timeout)
        if self.calls <= self._truncated_failures:
            yield CodexResponsesEvent(
                event="response.output_text.delta",
                data={"delta": "partial"},
            )
            return
        if self.calls <= self._transient_failures:
            yield CodexResponsesEvent(
                event="error",
                data={
                    "error": {
                        "code": "server_is_overloaded",
                        "message": "try later",
                    }
                },
            )
            return
        yield CodexResponsesEvent(
            event="response.output_text.delta",
            data={"delta": "ok"},
        )
        yield CodexResponsesEvent(
            event="response.completed",
            data={"response": {"output_text": "ok"}},
        )


def _config() -> ExperimentConfig:
    return ExperimentConfig(
        observation_window_ceiling=40,
        runtime=build_test_runtime_config(),
        default_model_id="codex-subscription",
        models={
            "codex-subscription": ModelConfig(
                model_name="gpt-test",
                provider="openai-codex",
                stream=True,
            )
        },
        retry=RetryConfig(
            max_attempts=10,
            wait_min=0.0,
            wait_max=0.0,
            wait_multiplier=0.0,
        ),
    )


@pytest.mark.asyncio
async def test_codex_transient_failure_reaches_success_after_retry_boundary() -> None:
    config = _config()
    client = _FailThenCompleteResponsesClient(transient_failures=3)
    provider = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        _StaticTokenProvider(),
    )
    service = SingleCallInferenceService(
        config=config,
        model_name="codex-subscription",
        llm_service=RetryWrappedLLMService(provider, config.retry),
        provider_capability_resolver=lambda provider_name: None,
    )

    result = await service.complete(
        [LLMMessage(role="user", content="retry transient provider failure")],
        deadline=create_local_deadline(60.0),
    )

    assert isinstance(result, Success), result
    assert result.unwrap().content == "ok"
    assert len(client.timeouts) == 4
    assert all(0.0 < timeout <= 60.0 for timeout in client.timeouts)


class _RecordingDiagnosticSink:
    def __init__(self) -> None:
        self.diagnostics: list[RuntimeDiagnosticDraft] = []

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.diagnostics.append(diagnostic)


@pytest.mark.asyncio
async def test_codex_truncated_stream_reaches_success_after_retry_boundary() -> None:
    config = _config()
    client = _FailThenCompleteResponsesClient(truncated_failures=1)
    diagnostics = _RecordingDiagnosticSink()
    provider = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        _StaticTokenProvider(),
    )
    service = SingleCallInferenceService(
        config=config,
        model_name="codex-subscription",
        llm_service=RetryWrappedLLMService(
            provider,
            config.retry,
            diagnostic_sink=diagnostics,
        ),
        provider_capability_resolver=lambda provider_name: None,
    )

    result = await service.complete(
        [LLMMessage(role="user", content="retry truncated provider stream")],
        deadline=create_local_deadline(60.0),
    )

    assert isinstance(result, Success), result
    assert result.unwrap().content == "ok"
    assert [diagnostic.code for diagnostic in diagnostics.diagnostics] == [
        RuntimeDiagnosticCode.INFERENCE_RETRY,
    ]


@pytest.mark.asyncio
async def test_codex_truncated_stream_exhaustion_keeps_transport_failure() -> None:
    config = _config().model_copy(
        update={
            "retry": RetryConfig(
                max_attempts=2,
                wait_min=0.0,
                wait_max=0.0,
                wait_multiplier=0.0,
            )
        }
    )
    client = _FailThenCompleteResponsesClient(truncated_failures=10)
    diagnostics = _RecordingDiagnosticSink()
    provider = CodexSubscriptionService(
        project_provider_config(config, {}),
        "codex-subscription",
        client,
        _StaticTokenProvider(),
    )
    service = SingleCallInferenceService(
        config=config,
        model_name="codex-subscription",
        llm_service=RetryWrappedLLMService(
            provider,
            config.retry,
            diagnostic_sink=diagnostics,
        ),
        provider_capability_resolver=lambda provider_name: None,
    )

    result = await service.complete(
        [LLMMessage(role="user", content="exhaust truncated provider stream")],
        deadline=create_local_deadline(60.0),
    )

    assert isinstance(result, Failure)
    failure = result.failure()
    assert failure.code is ProviderErrorCode.TRANSPORT_FAILED
    assert failure.context["retry_exhausted"] is True
    assert failure.context["retry_attempts"] == 2
    assert [diagnostic.code for diagnostic in diagnostics.diagnostics] == [
        RuntimeDiagnosticCode.INFERENCE_RETRY,
        RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED,
        RuntimeDiagnosticCode.INFERENCE_FAILED,
    ]


class _ScriptedAttemptProvider:
    def __init__(self, results: list[Result[ModelCompletion, ProviderError]]) -> None:
        self.results = results
        self.calls = 0

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        **kwargs: object,
    ) -> Result[ModelCompletion, ProviderError]:
        del messages, deadline, kwargs
        self.calls += 1
        return self.results.pop(0)


def _rate_limited(**context: JsonValue) -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.CAPACITY,
        code=ProviderErrorCode.RATE_LIMITED,
        summary="provider requested a later retry",
        location="scripted.complete",
        context=context,
        usage=UsageMetrics(input_tokens=3),
    )


def _ok() -> ModelCompletion:
    return ModelCompletion(content="ok", usage=UsageMetrics(), finish_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("fraction", [0.0, 0.5, 1.0])
async def test_shared_retry_jitters_within_exponential_bounds(
    monkeypatch: pytest.MonkeyPatch, fraction: float
) -> None:
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(
        "perdura.infra.runtime.inference.retry.anyio.sleep", record_sleep
    )
    monkeypatch.setattr(
        "random.SystemRandom.uniform",
        lambda self, lower, upper: lower + (upper - lower) * fraction,
    )
    provider = _ScriptedAttemptProvider(
        [Failure(_rate_limited()), Failure(_rate_limited()), Success(_ok())]
    )
    service = RetryWrappedLLMService(
        provider,
        RetryConfig(wait_min=1.0, wait_max=3.0, wait_multiplier=2.0),
    )

    result = await service.complete((), deadline=create_local_deadline(60.0))

    assert isinstance(result, Success)
    assert waits == [1.0 + fraction, 1.0 + 2.0 * fraction]
    assert provider.calls == 3


@pytest.mark.asyncio
async def test_shared_retry_honors_provider_delay_and_refuses_it_past_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(
        "perdura.infra.runtime.inference.retry.anyio.sleep", record_sleep
    )
    provider = _ScriptedAttemptProvider(
        [Failure(_rate_limited(retry_after_seconds=7.0)), Success(_ok())]
    )
    service = RetryWrappedLLMService(provider, RetryConfig(wait_min=0.0, wait_max=0.0))
    result = await service.complete((), deadline=create_local_deadline(60.0))
    assert isinstance(result, Success)
    assert waits == [7.0]

    blocked = _ScriptedAttemptProvider(
        [Failure(_rate_limited(retry_after_seconds=7.0))]
    )
    refused = await RetryWrappedLLMService(
        blocked, RetryConfig(wait_min=0.0, wait_max=0.0)
    ).complete((), deadline=create_local_deadline(1.0))
    assert isinstance(refused, Failure)
    assert refused.failure().code is ProviderErrorCode.TIMEOUT
    assert refused.failure().provider_called is False
    assert len(refused.failure().calls()) == 1
    assert blocked.calls == 1
    assert waits == [7.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("succeeds", [False, True])
async def test_shared_retry_flattens_adapter_attempts_in_actual_call_order(
    succeeds: bool,
) -> None:
    media_refusal = ProviderAttempt(code=ProviderErrorCode.INVALID_CONFIGURATION)
    outer_failure = _rate_limited().model_copy(
        update={"prior_attempts": (media_refusal,)}
    )
    final_refusal = ProviderAttempt(
        code=ProviderErrorCode.INVALID_RESPONSE, usage=UsageMetrics(input_tokens=5)
    )
    settled = (
        Success(_ok().model_copy(update={"prior_attempts": (final_refusal,)}))
        if succeeds
        else Failure(
            ProviderError(
                category=ProviderErrorCategory.CONFIGURATION,
                code=ProviderErrorCode.INVALID_CONFIGURATION,
                summary="configuration refused",
                location="scripted.complete",
                prior_attempts=(final_refusal,),
            )
        )
    )
    provider = _ScriptedAttemptProvider([Failure(outer_failure), settled])

    result = await RetryWrappedLLMService(
        provider, RetryConfig(wait_min=0.0, wait_max=0.0)
    ).complete((), deadline=create_local_deadline(60.0))

    outcome = result.unwrap() if isinstance(result, Success) else result.failure()
    assert outcome.prior_attempts == (*outer_failure.calls(), final_refusal)
    assert provider.calls == 2


pytestmark = pytest.mark.contract_family("runtime.provider")
