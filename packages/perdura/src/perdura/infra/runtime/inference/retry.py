"""Retrying ILLMService decorator for transient inference transport failures."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from random import SystemRandom
from time import time as wall_clock_time

import anyio
from loguru import logger
from opentelemetry.trace import Span
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonValue
from perdura.abi.plugin.provider import (
    ILLMService,
    LLMMessage,
    ModelCompletion,
    ProviderAttempt,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
)
from perdura.abi.plugin.provider_stream_liveness import (
    ProviderRequestStopped,
    provider_stop_bound,
    provider_stop_marked,
    wait_for_provider_stop,
)
from perdura.abi.plugin.upstream_error import UPSTREAM_ERROR_KEY, UpstreamErrorText
from perdura.abi.runtime_diagnostics import (
    RuntimeDiagnosticCode,
    RuntimeDiagnosticDraft,
    RuntimeDiagnosticSeverity,
)
from perdura.infra.telemetry.otel import CompletionCaptureConfig, get_tracer
from perdura.infra.telemetry.runtime_diagnostics import RuntimeDiagnosticSink
from perdura.infra.telemetry.startup import try_active
from perdura.kernel.execution.profile_config import RetryConfig
from perdura.kernel.execution.provider_calls import ProviderCallLog
from perdura.primitive.identities import (
    ContextId,
    InferenceAddress,
    OperationId,
    RunId,
    StepId,
)
from perdura.primitive.text_redaction import redact_exact_text
from returns.pipeline import is_successful
from returns.result import Failure, Result, Success

InferenceResult = Result[ModelCompletion, ProviderError]
_RETRY_JITTER = SystemRandom()
# The upstream text a failure log line carries, at most. The adapter already
# masked every request credential in it.
_LOGGED_UPSTREAM_CHARACTERS = 500


class RetryWrappedLLMService:
    """ILLMService decorator that owns retry control flow.

    `ILLMService.complete()` is a closed, reusable call boundary shared with
    setup provider smoke testing, which has no Step in scope at all, so Task
    and Step identity is an optional per-call addition rather than a
    constructor field: a caller that has a live Step passes its `run_id`/
    `step_id` to `complete()` and every diagnostic that call publishes carries
    them; a caller with none (e.g. provider smoke testing) passes none, and
    diagnostics keep carrying only the span's `trace_id`, unchanged from
    before this parameter existed.
    """

    def __init__(
        self,
        llm_service: ILLMService,
        retry: RetryConfig | None,
        diagnostic_sink: RuntimeDiagnosticSink | None = None,
        clock: Callable[[], float] = wall_clock_time,
        capture: CompletionCaptureConfig | None = None,
        completion_redaction_replacements: tuple[tuple[str, str], ...] = (),
    ) -> None:
        self._llm = llm_service
        self._retry = retry if retry is not None else RetryConfig()
        self._diagnostic_sink = diagnostic_sink
        self._clock = clock
        # `capture` gates whether a successful call's completion text is
        # attached to the `llm.request` span at all.
        # `None` (the default) behaves exactly like
        # `capture_completion_content=False`: no `llm.completion` attribute is
        # ever set.
        self._capture = capture
        self._completion_redaction_replacements = completion_redaction_replacements

    async def complete(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        # Optional so every existing caller that has no opinion (the
        # production Step path) keeps working unchanged: `None` resolves to
        # `self._retry.stream_idle_timeout_seconds`, RetryConfig's sole
        # authority for this value.
        # A caller with no retry loop of its own to yield a turn back to
        # (provider setup smoke testing) may pass an explicit override
        # instead.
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
        startup = try_active()
        if startup is not None:
            startup.mark_first_inference()
        retry = self._retry
        max_attempts = max(1, retry.max_attempts)
        effective_stream_idle_timeout_seconds = (
            stream_idle_timeout_seconds
            if stream_idle_timeout_seconds is not None
            else retry.stream_idle_timeout_seconds
        )
        # AOP seam: one span per logical inference request, parenting the
        # per-attempt provider spans. Without it the retries and the waits
        # between them exist only in a log line, so a slow inference cannot be
        # told apart from one that silently retried three times.
        with get_tracer().start_as_current_span(
            "llm.request",
            attributes={
                "llm.model": model_name,
                "llm.max_attempts": max_attempts,
                **(
                    {}
                    if context_id is None
                    else {"perdura.context_id": str(context_id)}
                ),
            },
        ) as request_span:
            started = anyio.current_time()
            result = await self._complete_with_retries(
                messages,
                request_span=request_span,
                retry=retry,
                max_attempts=max_attempts,
                model_name=model_name,
                deadline=deadline,
                stream_idle_timeout_seconds=effective_stream_idle_timeout_seconds,
                temperature=temperature,
                request_kwargs=request_kwargs,
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                inference_id=inference_id,
                calls=ProviderCallLog() if calls is None else calls,
            )
            if not is_successful(result):
                # One choke point for every _complete_with_retries exit path
                # (immediate non-retryable, retry-exhausted, deadline-expired
                # alike), so a terminal classification is recorded whether or
                # not the failure was retryable -- unlike
                # INFERENCE_RETRY_EXHAUSTED, which only fires when the retry
                # loop itself exhausts its budget.
                # How long the request ran, every attempt and backoff
                # included: the failure's own record of what it spent.
                error = result.failure().model_copy(
                    update={
                        "context": {
                            **result.failure().context,
                            "elapsed_ms": round(
                                (anyio.current_time() - started) * 1000.0, 1
                            ),
                        }
                    }
                )
                result = Failure(error)
                # The request's one closing line. Whether its failure is an
                # error is its caller's to say: a Run it fails logs that Run's
                # failure, while best-effort requests such as Run naming do not.
                logger.warning(
                    "[LLM] provider inference failed model={!r} {}",
                    model_name,
                    _failure_log_fields(error),
                )
                self._publish_diagnostic(
                    code=RuntimeDiagnosticCode.INFERENCE_FAILED,
                    severity=RuntimeDiagnosticSeverity.ERROR,
                    summary=f"{error.code.value}: inference failed model={model_name!r}",
                    span=request_span,
                    attempt=None,
                    provider=_provider_from_error(error),
                    delay_ms=None,
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    inference_id=inference_id,
                    provider_category=error.category.value,
                    provider_code=error.code.value,
                    cause_type=_str_context_value(
                        error.context, "cause_type", "error_type"
                    ),
                )
            return result

    async def _complete_with_retries(
        self,
        messages: Sequence[LLMMessage],
        *,
        request_span: Span,
        retry: RetryConfig,
        max_attempts: int,
        model_name: str,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        temperature: float,
        request_kwargs: dict[str, object] | None,
        calls: ProviderCallLog,
        context_id: ContextId | None = None,
        run_id: RunId | None = None,
        step_id: StepId | None = None,
        inference_id: OperationId | None = None,
    ) -> InferenceResult:
        # The count lives on the span, not on the service: one service instance
        # serves concurrent inferences, so per-request state must not be shared.
        attempt = 1
        request_span.set_attribute("llm.attempts", attempt)
        # The provider calls already made for this request, which the
        # provider billed; they ride on whatever outcome this request reaches.
        prior_attempts: tuple[ProviderAttempt, ...] = ()
        while True:
            if provider_stop_marked():
                # The host has already asked this wait to end. Another
                # provider call would spend the stop budget on a retry.
                raise _stopped_by_host(
                    model_name=model_name,
                    attempt=attempt,
                    during="before_attempt",
                )
            remaining = deadline.remaining_seconds(anyio.current_time())
            if remaining <= 0.0:
                return Failure(
                    _inference_deadline_error(
                        model_name=model_name,
                        attempt=attempt,
                        reason="before_attempt",
                        prior_attempts=prior_attempts,
                    )
                )
            calls.start()
            try:
                result = await self._one_provider_attempt(
                    messages,
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    model_name=model_name,
                    temperature=temperature,
                    request_kwargs=request_kwargs,
                    remaining=remaining,
                    attempt=attempt,
                )
            except TimeoutError:
                # The call was made and cancelled; whatever it measured is
                # lost with it.
                calls.end(ProviderAttempt(code=ProviderErrorCode.TIMEOUT))
                return Failure(
                    _inference_deadline_error(
                        model_name=model_name,
                        attempt=attempt,
                        reason="provider_attempt",
                        provider_called=True,
                        prior_attempts=prior_attempts,
                    )
                )
            if is_successful(result):
                completion = result.unwrap()
                calls.answer(completion)
                _record_received_calls(request_span, completion)
                _attach_completion_capture(
                    request_span,
                    completion,
                    capture=self._capture,
                    replacements=self._completion_redaction_replacements,
                )
                if not prior_attempts:
                    return result
                return Success(
                    completion.model_copy(
                        update={
                            "prior_attempts": (
                                *prior_attempts,
                                *completion.prior_attempts,
                            )
                        }
                    )
                )

            error = result.failure()
            calls.end(*error.calls())
            if provider_stop_marked():
                # The stop ended this attempt's wait, or raced its answer:
                # either way the request ends with the stop, not this error.
                raise _stopped_by_host(
                    model_name=model_name,
                    attempt=attempt,
                    during="attempt",
                    attempt_error=error,
                )
            if prior_attempts:
                error = error.model_copy(
                    update={"prior_attempts": (*prior_attempts, *error.prior_attempts)}
                )
            _record_failure_diagnostics(request_span, error)
            if not is_retryable_inference_error(error):
                return Failure(error)
            if attempt >= max_attempts:
                exhausted_error = error.model_copy(
                    update={
                        "summary": (
                            f"{error.summary}; retry budget exhausted after "
                            f"{max_attempts} attempt(s)"
                        ),
                        "context": {
                            **error.context,
                            "retry_exhausted": True,
                            "retry_attempts": max_attempts,
                            "model": model_name,
                        },
                    }
                )
                self._publish_diagnostic(
                    code=RuntimeDiagnosticCode.INFERENCE_RETRY_EXHAUSTED,
                    severity=RuntimeDiagnosticSeverity.ERROR,
                    summary=(
                        f"{error.code.value}: retry budget exhausted after "
                        f"{max_attempts} attempt(s) model={model_name!r}"
                    ),
                    span=request_span,
                    attempt=attempt,
                    provider=_provider_from_error(error),
                    delay_ms=None,
                    context_id=context_id,
                    run_id=run_id,
                    step_id=step_id,
                    inference_id=inference_id,
                )
                return Failure(exhausted_error)
            # From here the failed call is an earlier attempt of this request.
            prior_attempts = error.calls()
            wait_s = max(
                _retry_wait_seconds(retry, attempt), error.retry_after_seconds or 0.0
            )
            remaining = deadline.remaining_seconds(anyio.current_time())
            if remaining <= wait_s:
                return Failure(
                    _inference_deadline_error(
                        model_name=model_name,
                        attempt=attempt,
                        reason="retry_backoff",
                        retry_exhausted=True,
                        previous_error=error,
                        prior_attempts=prior_attempts,
                    )
                )
            logger.warning(
                "[LLM] provider inference failed, retrying model={!r} "
                "attempt={}/{} wait_s={:.3f} {}",
                model_name,
                attempt,
                max_attempts,
                wait_s,
                _failure_log_fields(error),
            )
            self._publish_diagnostic(
                code=RuntimeDiagnosticCode.INFERENCE_RETRY,
                severity=RuntimeDiagnosticSeverity.WARNING,
                summary=(
                    f"{error.code.value}: retrying model={model_name!r} "
                    f"attempt={attempt}/{max_attempts}"
                ),
                span=request_span,
                attempt=attempt,
                provider=_provider_from_error(error),
                delay_ms=wait_s * 1000.0,
                context_id=context_id,
                run_id=run_id,
                step_id=step_id,
                inference_id=inference_id,
            )
            request_span.add_event(
                "llm.backoff",
                attributes={
                    "llm.attempt": attempt,
                    "llm.wait_s": wait_s,
                    "llm.error_code": str(error.code),
                },
            )
            attempt += 1
            request_span.set_attribute("llm.attempts", attempt)
            try:
                with anyio.fail_after(deadline.remaining_seconds(anyio.current_time())):
                    if await wait_for_provider_stop(wait_s):
                        raise _stopped_by_host(
                            model_name=model_name,
                            attempt=attempt,
                            during="retry_backoff",
                        )
            except TimeoutError:
                return Failure(
                    _inference_deadline_error(
                        model_name=model_name,
                        attempt=attempt,
                        reason="retry_backoff",
                        retry_exhausted=True,
                        previous_error=error,
                        prior_attempts=prior_attempts,
                    )
                )

    async def _one_provider_attempt(
        self,
        messages: Sequence[LLMMessage],
        *,
        deadline: LocalDeadline,
        stream_idle_timeout_seconds: float,
        model_name: str,
        temperature: float,
        request_kwargs: dict[str, object] | None,
        remaining: float,
        attempt: int,
    ) -> InferenceResult:
        """One provider call, ended by its deadline or this host's stop.

        Unbound, the operation deadline is the only bound. Nothing is bound
        to sleep that deadline beside the call: ``wait_for_provider_stop``
        would sleep its whole argument, and a retry backoff already records
        that sleep. A bound stop is the same signal the host marks, and a
        call still in flight ends then instead of keeping the rest of that
        deadline.
        """

        settled: dict[str, InferenceResult | Exception] = {}

        async def call(scope: anyio.CancelScope) -> None:
            try:
                settled["result"] = await self._llm.complete(
                    messages,
                    deadline=deadline,
                    stream_idle_timeout_seconds=stream_idle_timeout_seconds,
                    model_name=model_name,
                    temperature=temperature,
                    request_kwargs=request_kwargs,
                )
            except Exception as error:
                settled["error"] = error
            scope.cancel()

        async def watch(scope: anyio.CancelScope) -> None:
            if await wait_for_provider_stop(remaining):
                scope.cancel()

        with anyio.fail_after(remaining):
            async with anyio.create_task_group() as group:
                group.start_soon(call, group.cancel_scope)
                if provider_stop_bound():
                    group.start_soon(watch, group.cancel_scope)

        result = settled.get("result")
        if isinstance(result, Success | Failure):
            return result
        if provider_stop_marked():
            raise _stopped_by_host(
                model_name=model_name,
                attempt=attempt,
                during="attempt",
            )
        error = settled.get("error")
        if isinstance(error, Exception):
            raise error
        raise TimeoutError

    def _publish_diagnostic(
        self,
        *,
        code: RuntimeDiagnosticCode,
        severity: RuntimeDiagnosticSeverity,
        summary: str,
        span: Span,
        attempt: int | None,
        provider: str | None,
        delay_ms: float | None,
        context_id: ContextId | None,
        run_id: RunId | None,
        step_id: StepId | None,
        inference_id: OperationId | None,
        provider_category: str | None = None,
        provider_code: str | None = None,
        cause_type: str | None = None,
    ) -> None:
        if self._diagnostic_sink is None:
            return
        self._diagnostic_sink.publish(
            RuntimeDiagnosticDraft(
                severity=severity,
                code=code,
                occurred_at=self._clock(),
                summary=summary,
                trace_id=_span_trace_id(span),
                attempt=attempt,
                provider=provider,
                delay_ms=delay_ms,
                context_id=context_id,
                inference_id=_inference_address(inference_id or run_id),
                code_run_id=None if step_id is None else str(step_id),
                operation_id=inference_id,
                provider_category=provider_category,
                provider_code=provider_code,
                cause_type=cause_type,
            )
        )


def _inference_address(identity: str | None) -> InferenceAddress | None:
    return None if identity is None else InferenceAddress(str(identity))


def _str_context_value(context: dict[str, JsonValue], *keys: str) -> str | None:
    """First key present in ``context`` whose value is a plain ``str``.

    Provider error context is ``dict[str, JsonValue]``; a diagnostic
    classification field is typed ``str | None``, so a non-string value
    (never expected in practice) is treated as absent rather than
    fabricated or coerced.
    """
    for key in keys:
        value = context.get(key)
        if isinstance(value, str):
            return value
    return None


def _record_received_calls(span: Span, completion: ModelCompletion) -> None:
    """How many native calls the reply carried, and their ids, in model order.

    The first is the one a Step runs; the rest are counted here and in the
    recorded completion only.
    """

    call_ids = [call.call_id for call in completion.tool_calls]
    call_ids.extend(
        call.call_id for call in completion.additional_calls if call.call_id is not None
    )
    span.set_attribute(
        "llm.tool_call_count",
        len(completion.tool_calls) + len(completion.additional_calls),
    )
    span.set_attribute("llm.tool_call_ids", call_ids)


def _span_trace_id(span: Span) -> str | None:
    trace_id = span.get_span_context().trace_id
    return format(trace_id, "032x") if trace_id else None


def _attach_completion_capture(
    span: Span,
    completion: ModelCompletion,
    *,
    capture: CompletionCaptureConfig | None,
    replacements: tuple[tuple[str, str], ...],
) -> None:
    """Attach a redacted, capped completion snapshot to the span when enabled.

    Reads only `completion.content` to build the span attribute; the
    `ModelCompletion` object itself, and therefore every agent-visible read
    path, is never modified
    (LLM-CAPTURE-AUTH-005). When `capture` is `None` or
    `capture_completion_content` is `False` (the default), this is a no-op:
    no `llm.completion` attribute is ever set.
    """
    if capture is None or not capture.capture_completion_content:
        return
    redacted = redact_exact_text(completion.content, replacements)
    span.set_attribute(
        "llm.completion",
        _truncate_completion(redacted, capture.completion_content_char_limit),
    )


def _truncate_completion(text: str, char_limit: int) -> str:
    """Hard-cut `text` at `char_limit`, marking the cut, never dropping silently.

    Mirrors `bounded_json_snapshot`'s cap-plus-marker pattern
    (`perdura.plugins.builtin.litellm.response_shape`) reimplemented for a plain
    string input rather than reused directly: a completion is already a
    string, so routing it through that function's JSON-serialization fallback
    would add quoting noise with no benefit.
    """
    if len(text) <= char_limit:
        return text
    omitted = len(text) - char_limit
    return f"{text[:char_limit]}...<truncated {omitted} chars>"


def _provider_from_error(error: ProviderError) -> str | None:
    """The configured provider name, read from the typed error's own context.

    Every builtin adapter's `ProviderError` already carries `context["provider"]`
    (`docs/architecture/provider-capability-and-inference.md`), so this reads
    the existing fact instead of asking `complete()`'s caller for a second copy.
    """
    provider = error.context.get("provider")
    return provider if isinstance(provider, str) and provider else None


def is_retryable_inference_error(error: ProviderError) -> bool:
    """Return whether an inference failure is transient transport pressure."""
    # CONTEXT_OVERFLOW is deliberately excluded: the same prompt retried
    # unchanged fails identically, so retrying here would only spend another
    # round trip on a certain rejection. It is not terminal, though -- the
    # continuation builder answers it by compacting Code History and retrying
    # the Step (PROVIDER-OVERFLOW-002), which this function has no say over.
    retryable_codes = (
        ProviderErrorCode.TIMEOUT,
        ProviderErrorCode.RATE_LIMITED,
        ProviderErrorCode.TRANSPORT_FAILED,
        ProviderErrorCode.UNAVAILABLE,
    )
    return error.code in retryable_codes and error.category in (
        ProviderErrorCategory.TRANSPORT,
        ProviderErrorCategory.CAPACITY,
    )


def _failure_status(
    error: ProviderError,
) -> tuple[UpstreamErrorText | None, int | None]:
    raw_upstream = error.context.get(UPSTREAM_ERROR_KEY)
    upstream = (
        UpstreamErrorText.model_validate(raw_upstream)
        if isinstance(raw_upstream, dict)
        else None
    )
    status = upstream.status if upstream is not None else None
    if status is None:
        raw_status = error.context.get("status")
        status = raw_status if isinstance(raw_status, int) else None
    return upstream, status


def _record_failure_diagnostics(span: Span, error: ProviderError) -> None:
    attributes: dict[str, str | int | float | bool] = {
        "llm.error.category": error.category.value,
        "llm.error.code": error.code.value,
        "llm.error.location": error.location,
    }
    for context_key, attribute_name in (
        ("timeout_owner", "llm.timeout.owner"),
        ("timeout_reason", "llm.timeout.reason"),
        ("transport_phase", "llm.transport.phase"),
        ("cause_type", "llm.error.cause_type"),
        ("error_type", "llm.error.type"),
        ("response_shape", "llm.error.response_shape"),
    ):
        value = error.context.get(context_key)
        if isinstance(value, str):
            attributes[attribute_name] = value
    details = _logged_details(error)
    if details is not None:
        attributes["llm.error.details"] = details
    timeout_seconds = error.context.get("timeout_seconds")
    if isinstance(timeout_seconds, (int, float)) and not isinstance(
        timeout_seconds, bool
    ):
        attributes["llm.timeout.seconds"] = timeout_seconds
    _, status = _failure_status(error)
    if status is not None:
        attributes["llm.error.status"] = status
    span.set_attributes(attributes)


def _failure_log_fields(error: ProviderError) -> str:
    """What a Host log line states about a failed provider call.

    A retried attempt states it at warning level and the request's final
    failure at error level; the fields are the same.
    """

    upstream, status = _failure_status(error)
    return (
        f"code={error.code} category={error.category} location={error.location} "
        f"status={status} upstream="
        f"{None if upstream is None else upstream.as_sentence()[:_LOGGED_UPSTREAM_CHARACTERS]!r} "
        f"timeout_owner={error.context.get('timeout_owner')!r} "
        f"timeout_reason={error.context.get('timeout_reason')!r} "
        f"transport_phase={error.context.get('transport_phase')!r} "
        f"cause_type={error.context.get('cause_type', error.context.get('error_type'))!r} "
        f"response_shape={error.context.get('response_shape')!r} "
        f"details={_logged_details(error)!r} "
        f"retry_exhausted={error.context.get('retry_exhausted', False)!r} "
        f"error={error.summary[:_LOGGED_UPSTREAM_CHARACTERS]!r}"
    )


def _stopped_by_host(
    *,
    model_name: str,
    attempt: int,
    during: str,
    attempt_error: ProviderError | None = None,
) -> ProviderRequestStopped:
    """Log that this host's stop ended the request, and the exception ending it.

    The stop is not a provider failure: nothing is published as one and no
    error is built for it. ``attempt_error`` is what an attempt the stop
    raced returned, kept in the line only.
    """

    logger.info(
        "[LLM] host stop ended the inference request model={!r} attempt={} "
        "during={} attempt_error_code={}",
        model_name,
        attempt,
        during,
        None if attempt_error is None else attempt_error.code,
    )
    return ProviderRequestStopped(
        f"the host stop ended the inference request model={model_name!r} "
        f"attempt={attempt} during={during}"
    )


def _logged_details(error: ProviderError) -> str | None:
    """The adapter's own statement of the exception, as the log keeps it."""

    details = error.context.get("details")
    if not isinstance(details, str) or not details:
        return None
    return details[:_LOGGED_UPSTREAM_CHARACTERS]


def _retry_wait_seconds(retry: RetryConfig, completed_attempt: int) -> float:
    raw_wait = retry.wait_multiplier * (2 ** max(0, completed_attempt - 1))
    bounded_wait = max(retry.wait_min, raw_wait)
    upper = max(0.0, min(retry.wait_max, bounded_wait))
    lower = min(upper, max(0.0, retry.wait_min))
    return _RETRY_JITTER.uniform(lower, upper)


def _inference_deadline_error(
    *,
    model_name: str,
    attempt: int,
    reason: str,
    retry_exhausted: bool = False,
    previous_error: ProviderError | None = None,
    provider_called: bool = False,
    prior_attempts: tuple[ProviderAttempt, ...] = (),
) -> ProviderError:
    """The operation deadline expired; Perdura, not the provider, ends the call.

    ``provider_called`` is true only when the deadline cancelled a call in
    flight. The request's earlier calls keep what they measured.
    """
    context: dict[str, JsonValue] = {
        "model": model_name,
        "timeout_owner": "operation_deadline",
        "timeout_reason": reason,
        "retry_attempts": attempt,
        "retry_exhausted": retry_exhausted,
    }
    if previous_error is not None:
        context.update(
            {
                "last_provider_category": previous_error.category.value,
                "last_provider_code": previous_error.code.value,
                "last_provider_location": previous_error.location,
            }
        )
        for key in (
            "provider",
            "error_type",
            "cause_type",
            "transport_phase",
            "upstream_code",
            "timeout_reason",
        ):
            value = previous_error.context.get(key)
            if value is not None:
                context[f"last_provider_{key}"] = value
    return ProviderError(
        category=ProviderErrorCategory.TRANSPORT,
        code=ProviderErrorCode.TIMEOUT,
        summary="Inference operation deadline expired",
        location="RetryWrappedLLMService._complete_with_retries",
        context=context,
        prior_attempts=prior_attempts,
        provider_called=provider_called,
    )
