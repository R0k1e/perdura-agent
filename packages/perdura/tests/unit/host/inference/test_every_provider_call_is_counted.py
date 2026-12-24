"""Every provider call an inference request made reaches its recorded outcome.

The provider bills each call, so a call the retry wrapper retried, a call it
stopped after, and a completion a Step rejected all keep what the provider
measured; a failure raised without calling the provider says so
(FAILED-USAGE-002/003/004).
"""

from __future__ import annotations

from collections.abc import Sequence

import pytest
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.provider import (
    LLMMessage,
    ModelCompletion,
    ModelToolCall,
    ProviderAttempt,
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
from perdura.app.config.experiment import RetryConfig
from perdura.infra.runtime.execution.model_request import (
    inference_request_failed,
)
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.execution.provider_calls import InterruptedCall, ProviderCallLog
from perdura.kernel.operation.deadline import create_local_deadline
from perdura.primitive.identities import (
    ContextId,
    RunId,
    StepId,
)
from returns.result import Failure, Result, Success

_MEASURED = UsageMetrics(input_tokens=10, output_tokens=5, total_tokens=15)


def _transport_failure() -> ProviderError:
    return ProviderError(
        category=ProviderErrorCategory.TRANSPORT,
        code=ProviderErrorCode.TRANSPORT_FAILED,
        summary="provider transport failed",
        location="test.provider.complete",
        usage=_MEASURED,
    )


def _completion() -> ModelCompletion:
    return ModelCompletion(
        content="Returning one.",
        usage=_MEASURED,
        finish_reason="tool_calls",
        tool_calls=(
            ModelToolCall(
                call_id="call-1",
                name="execute_python",
                arguments={"code": "return 1"},
            ),
        ),
    )


type _Scripted = Result[ModelCompletion, ProviderError] | Exception


class _ScriptedProvider:
    def __init__(
        self,
        results: Sequence[_Scripted],
        *,
        stops_at_the_end: ProviderStop | None = None,
    ) -> None:
        self._results = list(results)
        self._stops_at_the_end = stops_at_the_end

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
    ) -> Result[ModelCompletion, ProviderError]:
        del messages, deadline, stream_idle_timeout_seconds, model_name
        del temperature, request_kwargs
        del context_id, run_id, step_id
        if len(self._results) == 1 and self._stops_at_the_end is not None:
            self._stops_at_the_end.set()
        result = self._results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def _retrying(
    results: Sequence[_Scripted],
    *,
    max_attempts: int = 3,
    wait_seconds: float = 0.0,
) -> RetryWrappedLLMService:
    return RetryWrappedLLMService(
        _ScriptedProvider(results),
        RetryConfig(
            max_attempts=max_attempts,
            wait_min=wait_seconds,
            wait_max=wait_seconds,
        ),
    )


_RETRIED_TRANSPORT = ProviderAttempt(
    code=ProviderErrorCode.TRANSPORT_FAILED,
    cause=ProviderErrorCode.TRANSPORT_FAILED.value,
    usage=_MEASURED,
)


@pytest.mark.asyncio
async def test_a_retried_call_rides_on_the_completion_that_followed_it() -> None:
    result = await _retrying(
        [Failure(_transport_failure()), Success(_completion())]
    ).complete((), deadline=create_local_deadline(60.0))

    assert isinstance(result, Success)
    completion = result.unwrap()
    assert completion.usage == _MEASURED
    assert completion.prior_attempts == (_RETRIED_TRANSPORT,)


@pytest.mark.asyncio
async def test_an_exhausted_request_keeps_every_call_it_made() -> None:
    result = await _retrying(
        [Failure(_transport_failure()), Failure(_transport_failure())],
        max_attempts=2,
    ).complete((), deadline=create_local_deadline(60.0))

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.usage == _MEASURED
    assert error.prior_attempts == (_RETRIED_TRANSPORT,)
    assert error.calls() == (_RETRIED_TRANSPORT, _RETRIED_TRANSPORT)


@pytest.mark.asyncio
async def test_a_call_after_a_retry_that_fails_otherwise_keeps_the_retried_one() -> (
    None
):
    rejected = ProviderError(
        category=ProviderErrorCategory.AUTHENTICATION,
        code=ProviderErrorCode.AUTHENTICATION_FAILED,
        summary="credential rejected",
        location="test.provider.complete",
    )

    result = await _retrying(
        [Failure(_transport_failure()), Failure(rejected)]
    ).complete((), deadline=create_local_deadline(60.0))

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.code is ProviderErrorCode.AUTHENTICATION_FAILED
    assert error.usage is None
    assert error.provider_called
    assert error.prior_attempts == (_RETRIED_TRANSPORT,)


@pytest.mark.asyncio
async def test_a_deadline_during_backoff_is_not_a_provider_call() -> None:
    result = await _retrying(
        [Failure(_transport_failure())],
        wait_seconds=30.0,
    ).complete((), deadline=create_local_deadline(1.0))

    assert isinstance(result, Failure)
    error = result.failure()
    assert error.code is ProviderErrorCode.TIMEOUT
    assert not error.provider_called
    assert error.usage is None
    assert error.calls() == (_RETRIED_TRANSPORT,)


def test_a_failure_without_a_provider_call_cannot_carry_usage() -> None:
    with pytest.raises(ValueError, match="requires a provider call"):
        ProviderError(
            category=ProviderErrorCategory.TRANSPORT,
            code=ProviderErrorCode.TIMEOUT,
            summary="deadline expired",
            location="test",
            usage=_MEASURED,
            provider_called=False,
        )


def test_a_failed_inference_counts_every_call_its_request_made() -> None:
    provider_failure = _transport_failure().model_copy(
        update={
            "context": {"provider": "openai", "retry_exhausted": True},
            "prior_attempts": (_RETRIED_TRANSPORT,),
        }
    )

    failed = inference_request_failed(provider_failure, model_id="m")

    assert failed.model_failure is not None
    assert failed.model_failure.calls == 2


@pytest.mark.asyncio
async def test_a_stopped_request_keeps_the_calls_it_made() -> None:
    stop = ProviderStop()

    service = RetryWrappedLLMService(
        _ScriptedProvider(
            [Failure(_transport_failure()), Failure(_transport_failure())],
            stops_at_the_end=stop,
        ),
        RetryConfig(max_attempts=3, wait_min=0.0, wait_max=0.0),
    )

    calls = ProviderCallLog()
    with bind_provider_stop(stop), pytest.raises(ProviderRequestStopped):
        await service.complete((), deadline=create_local_deadline(60.0), calls=calls)

    assert calls.ended == (_RETRIED_TRANSPORT, _RETRIED_TRANSPORT)
    assert calls.interrupted is None


@pytest.mark.asyncio
async def test_a_call_whose_adapter_raises_is_counted_unmeasured() -> None:
    service = _retrying([Failure(_transport_failure()), LookupError("adapter bug")])
    calls = ProviderCallLog()

    with pytest.raises(LookupError):
        await service.complete((), deadline=create_local_deadline(60.0), calls=calls)

    assert calls.ended == (_RETRIED_TRANSPORT,)
    assert calls.interrupted == InterruptedCall()
