"""One inference request: retry an output-cap refusal once and label failures."""

from __future__ import annotations

import re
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
)
from perdura.abi.plugin.provider_finish_reason import normalize_finish_reason
from perdura.infra.runtime.inference.retry import RetryWrappedLLMService
from perdura.kernel.execution.profile_config import SystemRuntimeConfig
from perdura.kernel.execution.provider_calls import ProviderCallLog
from perdura.primitive.identities import ContextId, OperationId, RunId, StepId
from returns.pipeline import is_successful
from returns.result import Failure, Result, Success

InferenceResult = Result[ModelCompletion, ProviderError]

_AVAILABLE_OUTPUT_TOKENS_PATTERNS = (
    re.compile(r"available_tokens\s*[:=]\s*(\d+)", re.IGNORECASE),
    re.compile(r"available\s+tokens\s*[:=]\s*(\d+)", re.IGNORECASE),
    re.compile(r"=\s*(\d+)\s*$", re.IGNORECASE),
)
_OUTPUT_CAP_KEYWORD_PATTERNS = (
    re.compile(r"max_tokens\b", re.IGNORECASE),
    re.compile(r"available_tokens|available\s+tokens", re.IGNORECASE),
    re.compile(r"\boutput\s*cap\b", re.IGNORECASE),
)
_PROMPT_TOO_LONG_PATTERNS = (
    re.compile(r"prompt\s+is\s+too\s+long", re.IGNORECASE),
    re.compile(r"context_length\s*(?:exceeded)?", re.IGNORECASE),
    re.compile(r"prompt_too_long", re.IGNORECASE),
)


class SingleCallInferenceService:
    """One configured model's request through the Host retry service."""

    def __init__(
        self,
        config: SystemRuntimeConfig,
        model_name: str,
        llm_service: ILLMService,
        provider_capability_resolver: ProviderCapabilityResolver,
    ) -> None:
        self._config = config
        self._model_name = model_name
        self._llm_service = llm_service
        self._provider_capability_resolver = provider_capability_resolver

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        # `None` resolves to the retry service's own RetryConfig value.
        stream_idle_timeout_seconds: float | None = None,
        model_name: str = "",
        temperature: float = 0.0,
        request_kwargs: dict[str, object] | None = None,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        inference_id: OperationId | None = None,
        calls: ProviderCallLog | None = None,
    ) -> InferenceResult:
        model = model_name or self._model_name
        if model not in self._config.models:
            available_models = ", ".join(sorted(self._config.models))
            raise ValueError(
                "Unknown model for inference: "
                f"model_name={model!r} available_models=[{available_models}]"
            )
        options = {
            key: value
            for key, value in (request_kwargs or {}).items()
            if key != "model_name"
        }
        # The calls an output-cap retry made before the call that settles this
        # request; the provider billed them, so they ride on its outcome.
        earlier: tuple[ProviderAttempt, ...] = ()
        while True:
            result = await self._call(
                messages,
                deadline=deadline,
                stream_idle_timeout_seconds=(
                    self._config.retry.stream_idle_timeout_seconds
                    if stream_idle_timeout_seconds is None
                    else stream_idle_timeout_seconds
                ),
                model_name=model,
                temperature=float(temperature),
                request_kwargs=options,
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                inference_id=inference_id,
                calls=calls,
            )
            result = _after_earlier_attempts(result, earlier)
            if is_successful(result):
                completion = result.unwrap()
                return Success(
                    completion.model_copy(
                        update={
                            "finish_reason": normalize_finish_reason(
                                completion.finish_reason
                            )
                        }
                    )
                )
            error = result.failure()
            available = (
                None
                if error.context.get("retry_exhausted") is True
                else parse_available_output_tokens_from_error(_error_text(error))
            )
            if available is None or earlier:
                return Failure(self._labelled(error, model))
            earlier = error.calls()
            lower_cap = max(1, available - 64)
            options = {
                **options,
                "max_output_tokens": lower_cap,
                "max_tokens": lower_cap,
            }

    async def _call(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float,
        request_kwargs: dict[str, object],
        context_id: ContextId | None,
        run_id: RunId | None,
        step_id: StepId | None,
        inference_id: OperationId | None,
        calls: ProviderCallLog | None,
    ) -> InferenceResult:
        if isinstance(self._llm_service, RetryWrappedLLMService):
            return await self._llm_service.complete(
                tuple(messages),
                deadline=deadline,
                stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                model_name=model_name,
                temperature=temperature,
                request_kwargs=request_kwargs,
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                inference_id=inference_id,
                calls=calls,
            )
        if inference_id is not None:
            raise ValueError("Native Inference requires the Host retry service")
        # Identity is forwarded only when there is one: it is optional on
        # ILLMService.complete, and a service may not declare it.
        if context_id is None and run_id is None and step_id is None:
            return await self._llm_service.complete(
                tuple(messages),
                deadline=deadline,
                stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                model_name=model_name,
                temperature=temperature,
                request_kwargs=request_kwargs,
            )
        return await self._llm_service.complete(
            tuple(messages),
            deadline=deadline,
            stream_idle_timeout_seconds=stream_idle_timeout_seconds,
            model_name=model_name,
            temperature=temperature,
            request_kwargs=request_kwargs,
            context_id=context_id,
            run_id=run_id,
            step_id=step_id,
        )

    def _labelled(self, error: ProviderError, model: str) -> ProviderError:
        """Name a failure nothing will retry, with the URL the request went to."""

        text = _error_text(error)
        if (
            error.context.get("retry_exhausted") is True
            or parse_available_output_tokens_from_error(text) is not None
        ):
            return error
        if _is_prompt_too_long_error(text):
            kind, summary = "prompt_too_long", "Prompt too long for model context."
        elif error.category in (
            ProviderErrorCategory.TRANSPORT,
            ProviderErrorCategory.CAPACITY,
        ):
            return error
        else:
            kind, summary = "unknown", text
        url = self._request_url(model)
        return error.model_copy(
            update={
                "summary": f"{summary} request={url}" if url else summary,
                "context": {**error.context, "failure_kind": kind},
            }
        )

    def _request_url(self, model: str) -> str:
        config = self._config.models[model]
        capability = (
            self._provider_capability_resolver(config.provider)
            if config.provider.strip()
            else None
        )
        path = (
            "chat/completions" if capability is None else capability.debug_request_path
        )
        base_url = (config.api_base or "").strip()
        if not base_url and capability is not None:
            base_url = capability.resolve_default_base_url() or ""
        return f"{base_url.rstrip('/')}/{path}" if base_url else ""


def parse_available_output_tokens_from_error(error_msg: str) -> int | None:
    """Extract available output token budget from provider output-cap errors."""
    if not error_msg or _is_prompt_too_long_error(error_msg):
        return None
    if not any(pattern.search(error_msg) for pattern in _OUTPUT_CAP_KEYWORD_PATTERNS):
        return None
    for pattern in _AVAILABLE_OUTPUT_TOKENS_PATTERNS:
        match = pattern.search(error_msg)
        if match and (value := int(match.group(1))) >= 1:
            return value
    return None


def _is_prompt_too_long_error(error_msg: str) -> bool:
    return any(pattern.search(error_msg) for pattern in _PROMPT_TOO_LONG_PATTERNS)


def _error_text(error: ProviderError) -> str:
    context_text = " ".join(str(value) for value in error.context.values())
    return f"{error.summary} {context_text}" if context_text else error.summary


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


__all__ = [
    "SingleCallInferenceService",
    "parse_available_output_tokens_from_error",
]
