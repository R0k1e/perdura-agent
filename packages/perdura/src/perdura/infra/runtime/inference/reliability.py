"""Single-call inference reliability orchestration layer."""

from __future__ import annotations

from collections.abc import Sequence

from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ProviderAttempt,
    ProviderCapabilityResolver,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
)
from perdura.infra.runtime.inference.input_processor import (
    ExpectedOutputKind,
    InputProcessor,
)
from perdura.infra.runtime.inference.output_processor import (
    FailureKind,
    FailureSignal,
    InferenceDecisionStatus,
    OutputDecision,
    OutputProcessor,
)
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.execution.profile_config import SystemRuntimeConfig
from perdura.kernel.execution.provider_calls import ProviderCallLog
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from returns.pipeline import is_successful
from returns.result import Failure, Result, Success

InferenceResult = Result[ModelCompletion, ProviderError]


def _bound_input_processor(
    *,
    config: SystemRuntimeConfig,
    model_name: str,
    input_processor: InputProcessor | None,
    provider_capability_resolver: ProviderCapabilityResolver | None,
) -> InputProcessor:
    """Take the supplied processor, or build one from a scoped resolver."""

    if input_processor is not None:
        return input_processor
    if provider_capability_resolver is None:
        raise RuntimeError(
            "SingleCallInferenceService: building an InputProcessor needs a "
            "provider capability resolver already bound to the owner scope "
            f"chain it serves; model_name={model_name!r}"
        )
    return InputProcessor(
        config=config,
        model_name=model_name,
        provider_capability_resolver=provider_capability_resolver,
    )


class SingleCallInferenceService:
    """Reliability layer around a single executor invocation."""

    def __init__(
        self,
        config: SystemRuntimeConfig,
        model_name: str,
        llm_service: ILLMService,
        input_processor: InputProcessor | None = None,
        output_processor: OutputProcessor | None = None,
        provider_capability_resolver: ProviderCapabilityResolver | None = None,
    ) -> None:
        self._config = config
        self._llm_service = llm_service
        self._input_processor = _bound_input_processor(
            config=config,
            model_name=model_name,
            input_processor=input_processor,
            provider_capability_resolver=provider_capability_resolver,
        )
        self._output_processor = (
            output_processor if output_processor is not None else OutputProcessor()
        )

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        # Forwarded verbatim to the wrapped ILLMService; `None` (every
        # production Step caller) resolves through that service's own
        # RetryConfig-backed default. A caller with no retry loop of its own
        # (provider setup smoke testing) may pass an explicit override.
        stream_idle_timeout_seconds: float | None = None,
        model_name: str = "",
        temperature: float = 0.0,
        expected_output_kind: ExpectedOutputKind = ExpectedOutputKind.TEXT,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        inference_id: OperationId | None = None,
        calls: ProviderCallLog | None = None,
    ) -> InferenceResult:
        # `retry.py` and every ILLMService implementation already take extra
        # provider fields as one explicit `request_kwargs` dict; this took a
        # loose `**kwargs` passthrough instead, so a caller using the dict
        # convention had its whole dict absorbed as a single
        # `kwargs["request_kwargs"]` entry rather than merged in. No caller
        # (production or test) ever passed a bare extra field here, so the
        # loose form was dead ambiguity, not a used compatibility path.
        request = self._input_processor.build_request(
            messages,
            model_name=model_name,
            temperature=temperature,
            expected_output_kind=expected_output_kind,
            **(request_kwargs or {}),
        )
        retried_output_cap_once = False
        request_kwargs = dict(request.request_kwargs)
        # Forwarded only when the caller actually has a live Step identity.
        # ILLMService.complete declares run_id/step_id as optional with a
        # None default, but several ILLMService test doubles across the suite
        # (e.g. packages/perdura/tests/helpers/mock_provider.py) predate that
        # addition and accept no such keyword at all, not even None; passing
        # it unconditionally breaks them with an unexpected-keyword TypeError.
        # A **dict spread would satisfy this same conditional without the
        # duplicated call, but a dict[str, object] can't be proven to match
        # ILLMService.complete's precisely typed keyword parameters.
        has_identity = (
            context_id is not None or run_id is not None or step_id is not None
        )
        # ILLMService.complete's stream_idle_timeout_seconds is required, so an
        # omitted override is resolved to a real float here -- RetryConfig's
        # own default -- rather than forwarded as None.
        effective_stream_idle_timeout_seconds = (
            stream_idle_timeout_seconds
            if stream_idle_timeout_seconds is not None
            else self._config.retry.stream_idle_timeout_seconds
        )

        # The calls an output-cap retry made before the call that settles this
        # request; the provider billed them, so they ride on its outcome.
        earlier_attempts: tuple[ProviderAttempt, ...] = ()
        for attempt in range(2):
            if inference_id is not None:
                if not isinstance(self._llm_service, RetryWrappedLLMService):
                    raise ValueError("Native Inference requires the Host retry service")
                result = await self._llm_service.complete(
                    request.messages,
                    deadline=deadline,
                    stream_idle_timeout_seconds=effective_stream_idle_timeout_seconds,
                    model_name=request.model_name,
                    temperature=request.temperature,
                    request_kwargs=request_kwargs,
                    context_id=context_id,
                    inference_id=inference_id,
                    calls=calls,
                )
            elif has_identity:
                result = await self._llm_service.complete(
                    request.messages,
                    deadline=deadline,
                    stream_idle_timeout_seconds=effective_stream_idle_timeout_seconds,
                    model_name=request.model_name,
                    temperature=request.temperature,
                    request_kwargs=request_kwargs,
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                )
            else:
                result = await self._llm_service.complete(
                    request.messages,
                    deadline=deadline,
                    stream_idle_timeout_seconds=effective_stream_idle_timeout_seconds,
                    model_name=request.model_name,
                    temperature=request.temperature,
                    request_kwargs=request_kwargs,
                )

            result = _after_earlier_attempts(result, earlier_attempts)
            if is_successful(result):
                completion = result.unwrap()
                decision = self._output_processor.assess_success(
                    content=completion.content,
                    usage=completion.usage,
                    finish_reason=completion.finish_reason,
                    debug_request_url=request.debug_request_url,
                )
                return self._decision_to_result(decision, completion=completion)

            error = result.failure()
            signal = self._output_processor.assess_failure(
                error,
                debug_request_url=request.debug_request_url,
            )
            if (
                attempt == 0
                and not retried_output_cap_once
                and signal.kind == FailureKind.OUTPUT_CAP_EXCEEDED
                and signal.available_output_tokens is not None
            ):
                retried_output_cap_once = self._apply_output_cap_retry(
                    request_kwargs,
                    signal.available_output_tokens,
                )
                if retried_output_cap_once:
                    earlier_attempts = error.calls()
                    continue
            return Failure(self._failure_from_signal(signal, error))

        return Failure(
            ProviderError(
                category=ProviderErrorCategory.RESPONSE,
                code=ProviderErrorCode.INVALID_RESPONSE,
                summary="Output cap recovery made no progress after retry",
                location="SingleCallInferenceService.complete",
            )
        )

    @staticmethod
    def _decision_to_result(
        decision: OutputDecision,
        *,
        completion: ModelCompletion,
    ) -> InferenceResult:
        # A rejection keeps what the provider billed for the completion it
        # rejects; an acceptance returns that completion with only the fields
        # the output processor decided replaced, so nothing else it carried
        # (reasoning continuity, earlier attempts) is lost.
        if decision.status is not InferenceDecisionStatus.ACCEPT:
            failure = decision.failure
            if failure is None:
                return Failure(
                    ProviderError(
                        category=ProviderErrorCategory.RESPONSE,
                        code=ProviderErrorCode.INVALID_RESPONSE,
                        summary="Inference rejected by output processor",
                        location="SingleCallInferenceService._decision_to_result",
                        usage=completion.usage,
                        prior_attempts=completion.prior_attempts,
                    )
                )
            return Failure(
                ProviderError(
                    category=ProviderErrorCategory.RESPONSE,
                    code=ProviderErrorCode.INVALID_RESPONSE,
                    summary=failure.message,
                    location="SingleCallInferenceService._decision_to_result",
                    context={"failure_kind": failure.kind.value},
                    usage=completion.usage,
                    prior_attempts=completion.prior_attempts,
                )
            )
        return Success(
            completion.model_copy(
                update={
                    "content": decision.content,
                    "usage": decision.usage,
                    "finish_reason": decision.finish_reason,
                }
            )
        )

    @staticmethod
    def _failure_from_signal(
        signal: FailureSignal,
        original: ProviderError,
    ) -> ProviderError:
        if signal.retryable:
            return original
        return original.model_copy(
            update={
                "summary": signal.message,
                "context": {
                    **original.context,
                    "failure_kind": signal.kind.value,
                },
            }
        )

    @staticmethod
    def _apply_output_cap_retry(
        request_kwargs: dict[str, object],
        available_output_tokens: int,
    ) -> bool:
        safety_margin = max(1, available_output_tokens - 64)
        if safety_margin <= 0:
            return False
        request_kwargs["max_output_tokens"] = safety_margin
        request_kwargs["max_tokens"] = safety_margin
        return True


def _after_earlier_attempts(
    result: InferenceResult,
    earlier_attempts: tuple[ProviderAttempt, ...],
) -> InferenceResult:
    """Put this request's earlier calls ahead of the ones this call recorded."""
    if not earlier_attempts:
        return result
    if is_successful(result):
        completion = result.unwrap()
        return Success(
            completion.model_copy(
                update={
                    "prior_attempts": (*earlier_attempts, *completion.prior_attempts)
                }
            )
        )
    error = result.failure()
    return Failure(
        error.model_copy(
            update={"prior_attempts": (*earlier_attempts, *error.prior_attempts)}
        )
    )


__all__ = ["SingleCallInferenceService"]
