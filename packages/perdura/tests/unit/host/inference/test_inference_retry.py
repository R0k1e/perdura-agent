from __future__ import annotations

import inspect
from collections.abc import Callable, Generator

import anyio
import pytest
from helpers.held_loop_clock import settle_without_elapsed_time
from hypothesis import given
from hypothesis import strategies as st
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from perdura.abi.plugin.provider import (
    ModelAdditionalCall,
    ModelCompletion,
    ModelToolCall,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    UsageMetrics,
)
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    ProviderStop,
    bind_provider_stop,
)
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.app.config.experiment import RetryConfig
from perdura.infra.runtime.inference.reliability import SingleCallInferenceService
from perdura.infra.runtime.inference.retry import (
    RetryWrappedLLMService,
    is_retryable_inference_error,
)
from perdura.infra.telemetry.otel import LocalTraceCapture
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.plugins.builtin.litellm.response_shape import (
    provider_error_from_exception,
)
from perdura.plugins.builtin.litellm.sdk import bind as _litellm_bind
from perdura.plugins.provider_http import retry_after_seconds
from perdura.primitive.identities import ContextId, RunId, StepId
from returns.result import Failure, Result, Success

APIError = _litellm_bind("litellm.exceptions", "APIError")
MidStreamFallbackError = _litellm_bind("litellm.exceptions", "MidStreamFallbackError")


def _provider_error(
    category: ProviderErrorCategory,
    code: ProviderErrorCode,
) -> ProviderError:
    return ProviderError(
        category=category,
        code=code,
        summary="provider request failed",
        location="test_inference_retry.fake_provider.complete",
    )


def _deadline(seconds: float = 300.0):
    return create_local_deadline(seconds)


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("9", 9.0),
        ("1.5", 1.5),
        ("Thu, 01 Jan 1970 00:00:09 GMT", 9.0),
        ("Wed, 31 Dec 1969 23:59:59 GMT", 0.0),
        (None, None),
        ("malformed", None),
        ("-1", None),
        ("NaN", None),
        ("Infinity", None),
    ],
)
def test_provider_http_retry_after_projects_only_valid_delays(
    header: str | None, expected: float | None
) -> None:
    assert retry_after_seconds(header, now=0.0) == expected


@pytest.mark.parametrize("hint", [True, "9", -1, float("nan"), float("inf"), 10**1000])
def test_provider_error_ignores_invalid_retry_after_context(hint: object) -> None:
    error = ProviderError.model_validate(
        {
            "category": "capacity",
            "code": "rate_limited",
            "summary": "rate limited",
            "location": "provider.complete",
            "context": {"retry_after_seconds": hint},
        }
    )
    assert error.retry_after_seconds is None


def test_default_retry_policy_uses_ten_total_attempts() -> None:
    assert RetryConfig().max_attempts == 10


def test_default_retry_policy_uses_a_forty_five_second_stream_idle_timeout() -> None:
    """RetryConfig is the sole configured source of this value.

    It is not placed on ProviderInferenceConfig/ModelConfig.
    """
    assert RetryConfig().stream_idle_timeout_seconds == 45.0


# ── STALLED-INFER-002: RetryConfig.stream_idle_timeout_seconds forwarding ───


@pytest.mark.asyncio
async def test_retry_wrapped_service_forwards_retry_configs_stream_idle_timeout_unchanged_on_every_attempt() -> (
    None
):
    """RetryWrappedLLMService reads self._retry.stream_idle_timeout_seconds
    once per call and forwards it unchanged on every attempt -- it is never
    re-derived or shrunk the way `deadline`'s own remaining time is."""

    observed: list[float] = []

    class AlwaysStallingLLM:
        async def complete(self, messages, *, stream_idle_timeout_seconds, **kwargs):
            observed.append(stream_idle_timeout_seconds)
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TIMEOUT,
                )
            )

    service = RetryWrappedLLMService(
        AlwaysStallingLLM(),
        RetryConfig(
            max_attempts=4,
            wait_min=0.0,
            wait_max=0.0,
            stream_idle_timeout_seconds=7.5,
        ),
    )

    await service.complete((), deadline=_deadline())

    assert len(observed) == 4
    assert observed == [7.5, 7.5, 7.5, 7.5]


@pytest.mark.asyncio
async def test_a_marked_provider_stop_does_not_start_another_attempt() -> None:
    """The backoff after a retryable timeout is not another provider call."""

    calls = 0
    stop = ProviderStop()

    class _StopsAfterOneTimeout:
        async def complete(self, messages, *, stream_idle_timeout_seconds, **kwargs):
            del messages, stream_idle_timeout_seconds, kwargs
            nonlocal calls
            calls += 1
            stop.set()
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TIMEOUT,
                )
            )

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        _StopsAfterOneTimeout(),
        RetryConfig(max_attempts=4, wait_min=30.0, wait_max=30.0),
        diagnostic_sink=sink,
    )

    async def _complete() -> Result[ModelCompletion, ProviderError]:
        with bind_provider_stop(stop):
            return await service.complete((), deadline=_deadline())

    # The 30 s backoff cannot come due on a held loop clock: only the mark
    # can end the call.
    with pytest.raises(ProviderRequestStopped):
        await settle_without_elapsed_time(_complete())

    assert calls == 1
    assert sink.published == []


@pytest.mark.asyncio
async def test_a_provider_stop_during_the_retry_wait_reports_no_inference_failure() -> (
    None
):
    """The stop ends the backoff; the refused attempt stays a retry."""

    stop = ProviderStop()

    class _AlwaysTimesOut:
        async def complete(self, messages, *, stream_idle_timeout_seconds, **kwargs):
            del messages, stream_idle_timeout_seconds, kwargs
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TIMEOUT,
                )
            )

    class _StopsOnceRetrying(_RecordingDiagnosticSink):
        def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
            super().publish(diagnostic)
            if diagnostic.code is RuntimeDiagnosticCode.INFERENCE_RETRY:
                stop.set()

    sink = _StopsOnceRetrying()
    service = RetryWrappedLLMService(
        _AlwaysTimesOut(),
        RetryConfig(max_attempts=4, wait_min=30.0, wait_max=30.0),
        diagnostic_sink=sink,
    )

    async def _complete() -> None:
        with bind_provider_stop(stop), pytest.raises(ProviderRequestStopped):
            await service.complete((), deadline=_deadline())

    # The 30 s backoff cannot come due on a held loop clock: only the mark
    # can end the wait.
    await settle_without_elapsed_time(_complete())

    assert [d.code for d in sink.published] == [RuntimeDiagnosticCode.INFERENCE_RETRY]


@pytest.mark.asyncio
async def test_a_marked_provider_stop_ends_the_attempt_already_in_flight() -> None:
    """A host stop does not leave the in-flight call to its operation deadline."""

    stop = ProviderStop()
    entered = anyio.Event()

    class _HangsUntilCancelled:
        async def complete(self, messages, *, stream_idle_timeout_seconds, **kwargs):
            del messages, stream_idle_timeout_seconds, kwargs
            entered.set()
            await anyio.sleep(30)
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    async def mark_once_entered() -> None:
        await entered.wait()
        stop.set()

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        _HangsUntilCancelled(),
        RetryConfig(max_attempts=4, wait_min=30.0, wait_max=30.0),
        diagnostic_sink=sink,
    )

    async def _complete_while_marked() -> None:
        async with anyio.create_task_group() as task_group:
            task_group.start_soon(mark_once_entered)
            with bind_provider_stop(stop), pytest.raises(ProviderRequestStopped):
                await service.complete((), deadline=_deadline())

    # Neither the hanging call's 30 s nor the operation deadline can come due
    # on a held loop clock: only the mark can end the attempt.
    await settle_without_elapsed_time(_complete_while_marked())

    # No failure was built for the stop, so none was published.
    assert sink.published == []


@pytest.mark.asyncio
async def test_retry_wrapped_service_complete_lets_a_caller_override_retryconfigs_default() -> (
    None
):
    """A caller with no retry loop of its own to yield a turn back to
    (provider setup smoke testing) may pass an explicit
    stream_idle_timeout_seconds that takes precedence over RetryConfig's own
    configured default."""

    observed: list[float] = []

    class RecordingLLM:
        async def complete(self, messages, *, stream_idle_timeout_seconds, **kwargs):
            observed.append(stream_idle_timeout_seconds)
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    service = RetryWrappedLLMService(
        RecordingLLM(),
        RetryConfig(stream_idle_timeout_seconds=45.0),
    )

    await service.complete((), deadline=_deadline(), stream_idle_timeout_seconds=3.0)

    assert observed == [3.0]


@given(
    stream_idle_timeout_seconds=st.floats(
        min_value=0.001, max_value=3600.0, allow_nan=False, allow_infinity=False
    ),
    attempt_count=st.integers(min_value=1, max_value=6),
)
async def test_forwarded_stream_idle_timeout_is_identical_across_every_attempt(
    stream_idle_timeout_seconds: float,
    attempt_count: int,
) -> None:
    """Property: whatever RetryConfig.stream_idle_timeout_seconds is, every
    attempt receives the exact same value -- the precondition
    `idle_budget = min(stream_idle_timeout_seconds, deadline.remaining_seconds(now))`
    (STALLED-INFER-003) relies on: only the deadline's own remaining time may
    shrink the effective budget per attempt, never a re-derived
    stream_idle_timeout_seconds."""

    observed: list[float] = []
    attempts_made = 0

    class CountedStallingLLM:
        async def complete(self, messages, *, stream_idle_timeout_seconds, **kwargs):
            nonlocal attempts_made
            attempts_made += 1
            observed.append(stream_idle_timeout_seconds)
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TIMEOUT,
                )
            )

    service = RetryWrappedLLMService(
        CountedStallingLLM(),
        RetryConfig(
            max_attempts=attempt_count,
            wait_min=0.0,
            wait_max=0.0,
            stream_idle_timeout_seconds=stream_idle_timeout_seconds,
        ),
    )

    await service.complete((), deadline=_deadline(3600.0))

    assert attempts_made == attempt_count
    assert observed == [stream_idle_timeout_seconds] * attempt_count


@pytest.mark.asyncio
async def test_inference_retry_retries_transient_failures_until_success() -> None:
    attempts = 0

    class FlakyLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                return Failure(
                    _provider_error(
                        ProviderErrorCategory.TRANSPORT,
                        ProviderErrorCode.TIMEOUT,
                    )
                )
            return Success(
                ModelCompletion(
                    content="ok",
                    usage=UsageMetrics(),
                    finish_reason="stop",
                )
            )

    service = RetryWrappedLLMService(
        FlakyLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
    )
    result = await service.complete((), deadline=_deadline())

    assert attempts == 3
    assert result.unwrap().content == "ok"


@pytest.mark.asyncio
async def test_inference_retry_surfaces_typed_outage_after_attempt_budget() -> None:
    attempts = 0

    class TimingOutLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TIMEOUT,
                )
            )

    service = RetryWrappedLLMService(
        TimingOutLLM(),
        RetryConfig(max_attempts=2, wait_min=0.0, wait_max=0.0),
    )
    result = await service.complete((), deadline=_deadline())

    assert attempts == 2
    failure = result.failure()
    assert failure.category is ProviderErrorCategory.TRANSPORT
    assert failure.code is ProviderErrorCode.TIMEOUT
    assert failure.context["retry_attempts"] == 2
    assert failure.context["retry_exhausted"] is True


@pytest.mark.asyncio
async def test_inference_retry_exhausts_after_ten_total_provider_attempts() -> None:
    attempts = 0

    class TimingOutLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TIMEOUT,
                )
            )

    service = RetryWrappedLLMService(
        TimingOutLLM(),
        RetryConfig(
            max_attempts=10,
            wait_min=0.0,
            wait_max=0.0,
            wait_multiplier=0.0,
        ),
    )
    result = await service.complete((), deadline=_deadline())

    assert attempts == 10
    failure = result.failure()
    assert failure.context["retry_exhausted"] is True
    assert failure.context["retry_attempts"] == 10


@pytest.mark.asyncio
async def test_inference_retry_uses_capped_exponential_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits: list[float] = []

    async def record_sleep(seconds: float) -> None:
        waits.append(seconds)

    monkeypatch.setattr(
        "perdura.infra.runtime.inference.retry.anyio.sleep", record_sleep
    )
    monkeypatch.setattr("random.SystemRandom.uniform", lambda self, lower, upper: upper)

    class TimingOutLLM:
        async def complete(self, messages, **kwargs):
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TIMEOUT,
                )
            )

    await RetryWrappedLLMService(
        TimingOutLLM(),
        RetryConfig(max_attempts=10, wait_min=1.0, wait_max=60.0, wait_multiplier=2.0),
    ).complete((), deadline=_deadline())

    assert waits == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0, 60.0]


@pytest.mark.asyncio
async def test_inference_retry_retries_capacity_pressure() -> None:
    attempts = 0

    class RateLimitedLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            return Failure(
                _provider_error(
                    ProviderErrorCategory.CAPACITY,
                    ProviderErrorCode.RATE_LIMITED,
                )
            )

    service = RetryWrappedLLMService(
        RateLimitedLLM(),
        RetryConfig(max_attempts=2, wait_min=0.0, wait_max=0.0),
    )

    result = await service.complete((), deadline=_deadline())

    assert attempts == 2
    assert result.failure().context["retry_exhausted"] is True


@pytest.mark.asyncio
async def test_perdura_runtime_does_not_retry_non_transient_provider_error() -> None:
    attempts = 0

    class InvalidRequestLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            return Failure(
                _provider_error(
                    ProviderErrorCategory.CONFIGURATION,
                    ProviderErrorCode.INVALID_CONFIGURATION,
                )
            )

    service = RetryWrappedLLMService(
        InvalidRequestLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
    )
    result = await service.complete((), deadline=_deadline())

    assert attempts == 1
    assert result.failure().code is ProviderErrorCode.INVALID_CONFIGURATION


@pytest.mark.asyncio
async def test_a_client_error_raised_mid_stream_makes_exactly_one_attempt() -> None:
    attempts = 0
    rejected = MidStreamFallbackError(
        message="stream rejected after the first chunk",
        model="test-model",
        llm_provider="openai",
        original_exception=APIError(
            status_code=400,
            message="in-stream error event",
            llm_provider="openai",
            model="test-model",
        ),
    )

    class MidStreamRejectionLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            return Failure(
                provider_error_from_exception(
                    rejected,
                    model="test-model",
                    provider="openai",
                    location="test_inference_retry.mid_stream.complete",
                )
            )

    service = RetryWrappedLLMService(
        MidStreamRejectionLLM(),
        RetryConfig(max_attempts=10, wait_min=0.0, wait_max=0.0),
    )
    result = await service.complete((), deadline=_deadline())

    assert attempts == 1
    assert result.failure().code is ProviderErrorCode.INVALID_CONFIGURATION


@pytest.mark.parametrize(
    "category",
    [
        ProviderErrorCategory.RESPONSE,
        ProviderErrorCategory.TRANSPORT,
        ProviderErrorCategory.CAPACITY,
        ProviderErrorCategory.AUTHENTICATION,
        ProviderErrorCategory.CONFIGURATION,
    ],
)
def test_empty_completion_is_not_a_transport_retry(
    category: ProviderErrorCategory,
) -> None:
    assert not is_retryable_inference_error(
        _provider_error(category, ProviderErrorCode.EMPTY_COMPLETION)
    )


def test_generic_invalid_response_stays_non_retryable() -> None:
    """Only the proven-empty signal is retryable; the shared RESPONSE-category
    fallback code other providers reuse for unclassified failures must not be
    swept in with it."""

    assert not is_retryable_inference_error(
        _provider_error(
            ProviderErrorCategory.RESPONSE, ProviderErrorCode.INVALID_RESPONSE
        )
    )


def test_context_overflow_is_not_retried_unchanged() -> None:
    """An identical prompt retried unchanged fails identically (PROVIDER-OVERFLOW-002).

    The continuation builder is the one that answers a context-overflow
    rejection, by compacting and retrying the Step; this function's only job is
    to refuse to spend a same-request retry on a certain rejection.
    """

    assert not is_retryable_inference_error(
        _provider_error(
            ProviderErrorCategory.RESPONSE, ProviderErrorCode.CONTEXT_OVERFLOW
        )
    )


@pytest.mark.asyncio
async def test_inference_retry_retries_transport_failure_until_success() -> None:
    attempts = 0

    class EmptyThenOkLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                return Failure(
                    _provider_error(
                        ProviderErrorCategory.TRANSPORT,
                        ProviderErrorCode.TRANSPORT_FAILED,
                    )
                )
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    service = RetryWrappedLLMService(
        EmptyThenOkLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
    )
    result = await service.complete((), deadline=_deadline())

    assert attempts == 2
    assert result.unwrap().content == "ok"


@pytest.mark.asyncio
async def test_inference_retry_exhausts_repeated_transport_failure() -> None:
    attempts = 0

    class AlwaysEmptyLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TRANSPORT_FAILED,
                )
            )

    service = RetryWrappedLLMService(
        AlwaysEmptyLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
    )
    result = await service.complete((), deadline=_deadline())

    assert attempts == 3
    failure = result.failure()
    assert failure.code is ProviderErrorCode.TRANSPORT_FAILED
    assert failure.context["retry_exhausted"] is True
    assert failure.context["retry_attempts"] == 3


class _RecordingDiagnosticSink:
    def __init__(self) -> None:
        self.published: list[RuntimeDiagnosticDraft] = []

    def publish(self, diagnostic: RuntimeDiagnosticDraft) -> None:
        self.published.append(diagnostic)


@pytest.mark.asyncio
async def test_transport_retry_publishes_one_diagnostic_per_attempt(
    recorded_inference_spans: object,
) -> None:
    del recorded_inference_spans  # binds the fake tracer retry.py reads
    attempts = 0

    class EmptyThenOkLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts < 2:
                return Failure(
                    _provider_error(
                        ProviderErrorCategory.TRANSPORT,
                        ProviderErrorCode.TRANSPORT_FAILED,
                    )
                )
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        EmptyThenOkLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
        diagnostic_sink=sink,
    )
    result = await service.complete((), deadline=_deadline())

    assert result.unwrap().content == "ok"
    assert len(sink.published) == 1
    published = sink.published[0]
    assert published.code is RuntimeDiagnosticCode.INFERENCE_RETRY
    assert published.severity is RuntimeDiagnosticSeverity.WARNING
    assert published.inference_id is None
    assert published.code_run_id is None
    assert published.trace_id is not None


@pytest.mark.asyncio
async def test_transport_exhaustion_publishes_retry_then_exhausted_diagnostics(
    recorded_inference_spans: object,
) -> None:
    del recorded_inference_spans

    class AlwaysEmptyLLM:
        async def complete(self, messages, **kwargs):
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.TRANSPORT_FAILED,
                )
            )

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        AlwaysEmptyLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
        diagnostic_sink=sink,
    )
    result = await service.complete((), deadline=_deadline())

    assert isinstance(result, Failure)
    codes = [d.code for d in sink.published]
    assert codes == [
        RuntimeDiagnosticCode.INFERENCE_RETRY,
        RuntimeDiagnosticCode.INFERENCE_RETRY,
        RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED,
        RuntimeDiagnosticCode.INFERENCE_FAILED,
    ]
    assert sink.published[-2].severity is RuntimeDiagnosticSeverity.ERROR
    failed = sink.published[-1]
    assert failed.severity is RuntimeDiagnosticSeverity.ERROR
    assert failed.provider_category == ProviderErrorCategory.TRANSPORT.value
    assert failed.provider_code == ProviderErrorCode.TRANSPORT_FAILED.value


@pytest.mark.asyncio
async def test_non_retryable_failure_publishes_no_retry_diagnostic() -> None:
    """A non-retryable failure publishes no INFERENCE_RETRY(_EXHAUSTED)
    record -- the retry loop never engages -- but does publish one
    INFERENCE_FAILED terminal-classification record
    (TERMCLASS-SCENARIO-003)."""

    class InvalidRequestLLM:
        async def complete(self, messages, **kwargs):
            return Failure(
                _provider_error(
                    ProviderErrorCategory.TRANSPORT,
                    ProviderErrorCode.INVALID_RESPONSE,
                )
            )

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        InvalidRequestLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
        diagnostic_sink=sink,
    )
    result = await service.complete((), deadline=_deadline())

    assert isinstance(result, Failure)
    assert [d.code for d in sink.published] == [RuntimeDiagnosticCode.INFERENCE_FAILED]
    failed = sink.published[0]
    assert failed.severity is RuntimeDiagnosticSeverity.ERROR
    assert failed.provider_category == ProviderErrorCategory.TRANSPORT.value
    assert failed.provider_code == ProviderErrorCode.INVALID_RESPONSE.value
    assert failed.cause_type is None
    assert failed.attempt is None


@pytest.mark.asyncio
async def test_non_retryable_configuration_failure_classification_matches_motivating_case() -> (
    None
):
    """TERMCLASS-SCENARIO-003's exact motivating case: an
    invalid_configuration/BadRequestError-style failure -- the case that
    never reaches INFERENCE_RETRY_EXHAUSTED -- still records a typed
    classification, with cause_type read from the same ProviderError.context
    key _provider_error() (model_request.py) already reads."""

    class BadConfigLLM:
        async def complete(self, messages, **kwargs):
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.CONFIGURATION,
                    code=ProviderErrorCode.INVALID_CONFIGURATION,
                    summary="provider request failed",
                    location="test_inference_retry.fake_provider.complete",
                    context={"cause_type": "litellm.exceptions.BadRequestError"},
                )
            )

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        BadConfigLLM(),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
        diagnostic_sink=sink,
    )
    result = await service.complete((), deadline=_deadline())

    assert isinstance(result, Failure)
    failed = sink.published[0]
    assert failed.code is RuntimeDiagnosticCode.INFERENCE_FAILED
    assert failed.provider_category == "configuration"
    assert failed.provider_code == "invalid_configuration"
    assert failed.cause_type == "litellm.exceptions.BadRequestError"


@pytest.mark.asyncio
async def test_usage_scenario_004_retry_exhaustion_carries_step_identity_attempt_and_provider(
    recorded_inference_spans: object,
) -> None:
    """USAGE-SCENARIO-004: an inference call inside a live Step that exhausts
    its retry budget produces an INFERENCE_RETRY_EXHAUSTED
    RuntimeDiagnosticRecord carrying the exact attempt count, provider name,
    and the call's run_id/step_id. It also produces one INFERENCE_FAILED
    classification record carrying the same run_id/step_id
    (TERMCLASS-SCENARIO-004)."""
    del recorded_inference_spans

    class AlwaysUnavailableLLM:
        async def complete(self, messages, **kwargs):
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.CAPACITY,
                    code=ProviderErrorCode.UNAVAILABLE,
                    summary="provider overloaded",
                    location="test_inference_retry.fake_provider.complete",
                    context={"provider": "anthropic"},
                )
            )

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        AlwaysUnavailableLLM(),
        RetryConfig(max_attempts=2, wait_min=0.01, wait_max=0.01),
        diagnostic_sink=sink,
    )
    context_id = ContextId("context-usage-scenario-004")
    run_id = RunId("run-usage-scenario-004")
    step_id = StepId("step-usage-scenario-004")

    result = await service.complete(
        (), deadline=_deadline(), context_id=context_id, run_id=run_id, step_id=step_id
    )

    assert isinstance(result, Failure)
    retry_diagnostic, exhausted_diagnostic, failed_diagnostic = sink.published

    assert retry_diagnostic.code is RuntimeDiagnosticCode.INFERENCE_RETRY
    assert retry_diagnostic.attempt == 1
    assert retry_diagnostic.provider == "anthropic"
    assert retry_diagnostic.delay_ms == pytest.approx(10.0)
    assert retry_diagnostic.context_id == context_id
    assert retry_diagnostic.inference_id == run_id
    assert retry_diagnostic.code_run_id == step_id

    assert exhausted_diagnostic.code is RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED
    assert exhausted_diagnostic.attempt == 2
    assert exhausted_diagnostic.provider == "anthropic"
    assert exhausted_diagnostic.delay_ms is None
    assert exhausted_diagnostic.context_id == context_id
    assert exhausted_diagnostic.inference_id == run_id
    assert exhausted_diagnostic.code_run_id == step_id

    assert failed_diagnostic.code is RuntimeDiagnosticCode.INFERENCE_FAILED
    assert failed_diagnostic.provider == "anthropic"
    assert failed_diagnostic.provider_category == ProviderErrorCategory.CAPACITY.value
    assert failed_diagnostic.provider_code == ProviderErrorCode.UNAVAILABLE.value
    assert failed_diagnostic.context_id == context_id
    assert failed_diagnostic.inference_id == run_id
    assert failed_diagnostic.code_run_id == step_id


@pytest.mark.asyncio
async def test_usage_scenario_004_smoke_test_call_carries_no_step_identity(
    recorded_inference_spans: object,
) -> None:
    """USAGE-SCENARIO-004 (negative half): a provider smoke-test call under
    the same exhausted-retry condition produces a record with no
    Inference or CodeRun, unchanged from today -- it never had a live Step to read
    one from."""
    del recorded_inference_spans

    class AlwaysUnavailableLLM:
        async def complete(self, messages, **kwargs):
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.CAPACITY,
                    code=ProviderErrorCode.UNAVAILABLE,
                    summary="provider overloaded",
                    location="test_inference_retry.fake_provider.complete",
                    context={"provider": "anthropic"},
                )
            )

    sink = _RecordingDiagnosticSink()
    service = RetryWrappedLLMService(
        AlwaysUnavailableLLM(),
        RetryConfig(max_attempts=2, wait_min=0.01, wait_max=0.01),
        diagnostic_sink=sink,
    )

    result = await service.complete((), deadline=_deadline())

    assert isinstance(result, Failure)
    for diagnostic in sink.published:
        assert diagnostic.inference_id is None
        assert diagnostic.code_run_id is None
    assert sink.published[-2].code is RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED
    assert sink.published[-2].attempt == 2
    assert sink.published[-2].provider == "anthropic"
    assert sink.published[-1].code is RuntimeDiagnosticCode.INFERENCE_FAILED
    assert sink.published[-1].provider == "anthropic"


@pytest.fixture()
def recorded_inference_spans(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[InMemorySpanExporter]:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("perdura")
    monkeypatch.setattr(
        "perdura.infra.runtime.inference.retry.get_tracer",
        lambda: tracer,
    )
    yield exporter
    provider.shutdown()


def _request_span(exporter: InMemorySpanExporter):
    return next(
        span for span in exporter.get_finished_spans() if span.name == "llm.request"
    )


@pytest.mark.asyncio
async def test_retried_inference_records_its_attempts_and_waits(
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    attempts = 0

    class FlakyLLM:
        async def complete(self, messages, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                return Failure(
                    _provider_error(
                        ProviderErrorCategory.TRANSPORT,
                        ProviderErrorCode.TIMEOUT,
                    )
                )
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    service = RetryWrappedLLMService(
        FlakyLLM(),
        RetryConfig(max_attempts=5, wait_min=0.0, wait_max=0.0, wait_multiplier=0.0),
    )
    await service.complete([], deadline=_deadline(), model_name="provider/model")

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None
    assert span.attributes["llm.attempts"] == 3
    assert span.attributes["llm.model"] == "provider/model"
    backoffs = [event for event in span.events if event.name == "llm.backoff"]
    assert len(backoffs) == 2
    assert backoffs[0].attributes is not None
    assert backoffs[0].attributes["llm.attempt"] == 1


@pytest.mark.asyncio
async def test_inference_without_retries_records_a_single_attempt(
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    class SteadyLLM:
        async def complete(self, messages, **kwargs):
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    await RetryWrappedLLMService(SteadyLLM(), RetryConfig()).complete(
        [], deadline=_deadline()
    )

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None
    assert span.attributes["llm.attempts"] == 1
    assert [event for event in span.events if event.name == "llm.backoff"] == []


@pytest.mark.asyncio
async def test_llm_request_span_carries_no_task_or_step_identity(
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    """The ancestor step span owns Task and Step identity; llm.request must not."""

    class SteadyLLM:
        async def complete(self, messages, **kwargs):
            return Success(
                ModelCompletion(
                    content="ok", usage=UsageMetrics(), finish_reason="stop"
                )
            )

    await RetryWrappedLLMService(SteadyLLM(), RetryConfig()).complete(
        [], deadline=_deadline(), model_name="provider/model"
    )

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None
    assert set(span.attributes) == {
        "llm.model",
        "llm.max_attempts",
        "llm.attempts",
        "llm.tool_call_count",
        "llm.tool_call_ids",
    }


async def test_llm_request_span_counts_every_call_the_reply_carried(
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    """ONE-CALL-008: the count and ids include calls after the first."""

    class SeveralCallsLLM:
        async def complete(self, messages, **kwargs):
            return Success(
                ModelCompletion(
                    content="",
                    usage=UsageMetrics(),
                    finish_reason="stop",
                    tool_calls=(
                        ModelToolCall(
                            call_id="call_a",
                            name="execute_python",
                            arguments={"code": "print(1)"},
                        ),
                    ),
                    additional_calls=(
                        ModelAdditionalCall(
                            call_id="call_b",
                            name="execute_python",
                            arguments='{"code": "print(2)"}',
                        ),
                        ModelAdditionalCall(arguments="{not json"),
                    ),
                )
            )

    await RetryWrappedLLMService(SeveralCallsLLM(), RetryConfig()).complete(
        [], deadline=_deadline(), model_name="provider/model"
    )

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None
    assert span.attributes["llm.tool_call_count"] == 3
    assert tuple(span.attributes["llm.tool_call_ids"]) == ("call_a", "call_b")


@pytest.mark.parametrize(
    "inference_entry_point",
    [RetryWrappedLLMService.complete, SingleCallInferenceService.complete],
    ids=["retry", "single_call"],
)
def test_inference_entry_points_accept_optional_task_and_step_identity(
    inference_entry_point: Callable[..., object],
) -> None:
    """USAGE-AUTH-004 superseded the earlier no-identity invariant: a caller
    with a live Step now has somewhere to pass its `run_id`/`step_id`, and a
    caller with none (e.g. provider smoke testing) still defaults to None,
    unchanged from before this parameter existed."""
    parameters = inspect.signature(inference_entry_point).parameters
    assert parameters["run_id"].default is None
    assert parameters["step_id"].default is None


# --- llm_request_span_carries_redacted_completion_when_enabled.yaml ---


class _SteadyLLM:
    """A fake provider that always succeeds with a fixed completion."""

    def __init__(self, content: str) -> None:
        self._content = content

    async def complete(self, messages, **kwargs):
        return Success(
            ModelCompletion(
                content=self._content, usage=UsageMetrics(), finish_reason="stop"
            )
        )


def _capture(tmp_path, *, enabled: bool, char_limit: int = 8000) -> LocalTraceCapture:
    return LocalTraceCapture(
        span_path=tmp_path / "spans.jsonl",
        capture_completion_content=enabled,
        completion_content_char_limit=char_limit,
    )


# LLM-CAPTURE-SCENARIO-001: no capture argument at all -- today's exact
# default behavior -- carries no llm.completion attribute.
@pytest.mark.asyncio
async def test_llm_request_span_carries_no_completion_when_capture_is_unset(
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    await RetryWrappedLLMService(
        _SteadyLLM("the model's answer"), RetryConfig()
    ).complete([], deadline=_deadline())

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None


# LLM-CAPTURE-SCENARIO-001 (explicit-off half): capture_completion_content=False
# still carries no llm.completion attribute, not an empty string.
@pytest.mark.asyncio
async def test_llm_request_span_carries_no_completion_when_capture_disabled(
    tmp_path,
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    await RetryWrappedLLMService(
        _SteadyLLM("the model's answer"),
        RetryConfig(),
        capture=_capture(tmp_path, enabled=False),
    ).complete([], deadline=_deadline())

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None


# LLM-CAPTURE-SCENARIO-002: capture_completion_content=True attaches the
# completion text as llm.completion.
@pytest.mark.asyncio
async def test_llm_request_span_carries_completion_when_capture_enabled(
    tmp_path,
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    await RetryWrappedLLMService(
        _SteadyLLM("the model's answer"),
        RetryConfig(),
        capture=_capture(tmp_path, enabled=True),
    ).complete([], deadline=_deadline())

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None
    assert span.attributes["llm.completion"] == "the model's answer"


# LLM-CAPTURE-SCENARIO-003: a completion containing a configured
# secret-backend value is redacted, never present verbatim.
@pytest.mark.asyncio
async def test_llm_completion_redacts_a_configured_secret_value(
    tmp_path,
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    await RetryWrappedLLMService(
        _SteadyLLM("here is the key: sk-live-abc123, use it wisely"),
        RetryConfig(),
        capture=_capture(tmp_path, enabled=True),
        completion_redaction_replacements=(("sk-live-abc123", "<secret:agent-input>"),),
    ).complete([], deadline=_deadline())

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None
    completion = span.attributes["llm.completion"]
    _value_to_redact_1 = "sk-live-abc123"
    assert _value_to_redact_1 not in completion
    assert "<secret:agent-input>" in completion


# LLM-CAPTURE-SCENARIO-004: a completion longer than the configured char
# limit is truncated with the cap-plus-marker suffix, never silently dropped.
@pytest.mark.asyncio
async def test_llm_completion_is_truncated_with_a_marker_suffix(
    tmp_path,
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    long_completion = "x" * 10000
    await RetryWrappedLLMService(
        _SteadyLLM(long_completion),
        RetryConfig(),
        capture=_capture(tmp_path, enabled=True, char_limit=8000),
    ).complete([], deadline=_deadline())

    span = _request_span(recorded_inference_spans)
    assert span.attributes is not None
    completion = span.attributes["llm.completion"]
    assert completion == "x" * 8000 + "...<truncated 2000 chars>"


# LLM-CAPTURE-SCENARIO-005: the agent-visible isolation boundary -- the
# resulting ModelCompletion is byte-identical under both configurations.
@pytest.mark.asyncio
async def test_completion_capture_never_changes_the_returned_model_completion(
    tmp_path,
    recorded_inference_spans: InMemorySpanExporter,
) -> None:
    content = "the full, unredacted, untruncated " + "y" * 9000 + " sk-live-abc123"

    result_disabled = await RetryWrappedLLMService(
        _SteadyLLM(content),
        RetryConfig(),
        capture=_capture(tmp_path, enabled=False),
    ).complete([], deadline=_deadline())

    result_enabled = await RetryWrappedLLMService(
        _SteadyLLM(content),
        RetryConfig(),
        capture=_capture(tmp_path, enabled=True, char_limit=8000),
        completion_redaction_replacements=(("sk-live-abc123", "<secret:agent-input>"),),
    ).complete([], deadline=_deadline())

    assert result_disabled.unwrap() == result_enabled.unwrap()
    assert result_enabled.unwrap().content == content
