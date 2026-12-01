"""Shared LiteLLM response-shape validation and error classification."""

import json
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

import httpx
from perdura.abi.json import JsonValue
from perdura.abi.plugin.native_calls import (
    NO_NATIVE_CALLS,
    NativeCallPart,
    NativeCalls,
    NativeCallShapeError,
    native_calls,
    output_limit_calls,
)
from perdura.abi.plugin.provider import (
    ModelAdditionalCall,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
)
from perdura.abi.plugin.provider_finish_reason import normalize_finish_reason
from perdura.abi.plugin.upstream_error import (
    UPSTREAM_ERROR_KEY,
    error_body,
    upstream_error_text,
)
from perdura.plugins.provider_http import retry_after_seconds

_SNAPSHOT_CHAR_LIMIT = 8000
_INSTANT_INFERENCE_QUOTA_MARKER = "insufficient quota available for instant inference"
_CONTEXT_OVERFLOW_MARKERS = (
    "context_length_exceeded",
    "context window exceeded",
    "input exceeds the context window",
)
_REQUEST_TIMEOUT_STATUS = 408
_RATE_LIMIT_STATUS = 429
_SERVER_ERROR_STATUS = 500
_MISSING = object()


def _plain_usage_mapping(raw_usage: object) -> object:
    """Project usage as a mapping without the parent ResponseAPIUsage schema."""
    if raw_usage is None:
        return None
    if isinstance(raw_usage, Mapping):
        return {str(key): item for key, item in raw_usage.items()}
    dump = getattr(raw_usage, "model_dump", None)
    if callable(dump):
        dumped = dump(mode="json")
        if isinstance(dumped, dict):
            return dumped
    return raw_usage


def _attach_plain_usage(dumped: object, raw_usage: object) -> object:
    if not isinstance(dumped, dict):
        return dumped
    projected = {str(key): item for key, item in dumped.items()}
    projected["usage"] = _plain_usage_mapping(raw_usage)
    return projected


def _dump_with_plain_usage(value: object, model_dump: Callable[..., object]) -> object:
    """Dump ``value`` without serializing a Chat Completions usage dict as ResponseAPIUsage.

    LiteLLM types ``ResponsesAPIResponse.usage`` as ``ResponseAPIUsage``, then
    assigns a Chat Completions usage dict (``completion_tokens``,
    ``video_tokens``, ...) so its own logging dump includes those keys. Dumping
    the parent with that dict in place emits
    ``PydanticSerializationUnexpectedValue``. Usage is projected as a plain
    mapping first; the parent dump excludes the field.
    """
    raw_usage = getattr(value, "usage", _MISSING)
    if raw_usage is _MISSING or not isinstance(raw_usage, dict):
        return model_dump(mode="json")
    try:
        dumped = model_dump(mode="json", exclude={"usage"})
    except TypeError:
        dumped = model_dump(mode="json")
        if isinstance(dumped, dict):
            dumped = {str(key): item for key, item in dumped.items()}
            dumped.pop("usage", None)
        else:
            return dumped
    return _attach_plain_usage(dumped, raw_usage)


def bounded_json_snapshot(value: object) -> str:
    """A size-bounded JSON (or text) snapshot of an arbitrary third-party value.

    Type-boundary rationale: provider response/error payloads are third-party
    shapes (a pydantic model, a plain dict, or an opaque object) with no one
    exported schema; this captures whatever the object exposes for a
    diagnostic log without assuming its shape, and caps the result so one
    oversized payload cannot dominate a log line.
    """
    model_dump = getattr(value, "model_dump", None)
    dumped: object = value
    if callable(model_dump):
        try:
            dumped = _dump_with_plain_usage(value, model_dump)
        except Exception:
            dumped = value
    try:
        text = json.dumps(dumped, ensure_ascii=False, default=str)
    except TypeError:
        text = str(dumped)
    if len(text) <= _SNAPSHOT_CHAR_LIMIT:
        return text
    omitted = len(text) - _SNAPSHOT_CHAR_LIMIT
    return f"{text[:_SNAPSHOT_CHAR_LIMIT]}...<truncated {omitted} chars>"


class LiteLLMInvalidResponse(RuntimeError):
    """A LiteLLM response reached a terminal but unusable shape.

    ``raw_snapshot`` is deliberately kept separate from ``context``:
    ``context`` reaches the public ``ProviderError`` (retry logic and
    agent-visible failure text read it), while ``raw_snapshot`` is read only
    by the internal failure-diagnostic log line, so a raw provider payload
    never leaks into agent-visible text.
    """

    def __init__(
        self,
        summary: str,
        *,
        context: dict[str, JsonValue] | None = None,
        raw_snapshot: str | None = None,
    ) -> None:
        super().__init__(summary)
        self.context = context or {}
        self.raw_snapshot = raw_snapshot


class LiteLLMResponseShapeError(LiteLLMInvalidResponse):
    """The response did not contain the required chat-completion shape."""


@dataclass(frozen=True, slots=True)
class _LiteLLMChoiceMessage:
    """Validated message projection owned by the LiteLLM boundary."""

    content: str
    tool_calls: NativeCalls = NO_NATIVE_CALLS


@dataclass(frozen=True, slots=True)
class _LiteLLMChoice:
    """Validated choice projection owned by the LiteLLM boundary."""

    message: _LiteLLMChoiceMessage
    finish_reason: str | None


def require_first_choice(response: object, *, location: str) -> _LiteLLMChoice:
    """Validate and return the first choice from a third-party response.

    Type-boundary rationale: LiteLLM response models are third-party objects
    whose exported Python types vary by provider and LiteLLM version. The
    boundary therefore accepts ``object``, validates the small shape consumed
    by Perdura, and returns a concrete immutable projection rather than allowing
    an untyped provider object into the runtime.
    """
    choices = getattr(response, "choices", None)
    if (
        not isinstance(choices, Sequence)
        or isinstance(choices, str | bytes)
        or not choices
    ):
        raise LiteLLMResponseShapeError(
            f"{location}: LiteLLM response contained no choices",
            context={
                "response_shape": "choices_empty",
                "response_type": type(response).__qualname__,
            },
            raw_snapshot=bounded_json_snapshot(response),
        )
    first_choice = choices[0]
    message = getattr(first_choice, "message", None)
    finish_reason = getattr(first_choice, "finish_reason", None)
    if finish_reason is not None and not isinstance(finish_reason, str):
        raise LiteLLMResponseShapeError(
            f"{location}: LiteLLM response choice contained an invalid finish reason",
            context={
                "response_shape": "finish_reason_invalid",
                "response_type": type(response).__qualname__,
            },
            raw_snapshot=bounded_json_snapshot(response),
        )
    raw_content = getattr(message, "content", None)
    content, tool_calls = _model_tool_calls(
        getattr(message, "tool_calls", None),
        raw_content,
        output_limit=normalize_finish_reason(finish_reason or "") == "length",
    )
    if content is None:
        content = ""
    if not isinstance(content, str):
        content = ""
    return _LiteLLMChoice(
        message=_LiteLLMChoiceMessage(content=content, tool_calls=tool_calls),
        finish_reason=finish_reason,
    )


def _model_tool_calls(
    raw_calls: object, assistant_text: object, *, output_limit: bool
) -> tuple[object, NativeCalls]:
    """The choice's calls, in ``tool_calls`` order; only the first is validated."""

    if raw_calls is None:
        return assistant_text, NO_NATIVE_CALLS
    if not isinstance(raw_calls, Sequence) or isinstance(raw_calls, str | bytes):
        return assistant_text, NativeCalls(
            (),
            (),
            malformed_call=ModelAdditionalCall(
                arguments=bounded_json_snapshot(raw_calls)
            ),
        )
    parts = [
        NativeCallPart(
            call_id=_field(raw_call, "id") or _field(raw_call, "call_id"),
            name=_field(_field(raw_call, "function"), "name"),
            arguments=_field(_field(raw_call, "function"), "arguments"),
        )
        for raw_call in raw_calls
    ]
    if output_limit:
        return output_limit_calls(
            parts,
            assistant_text if isinstance(assistant_text, str) else "",
            location="LiteLLMResponseShape.output_limit_calls",
        )
    try:
        return assistant_text, native_calls(
            parts, location="LiteLLMResponseShape.tool_calls"
        )
    except NativeCallShapeError as exc:
        raise LiteLLMResponseShapeError(str(exc), context=exc.context) from exc


def _field(value: object, name: str) -> object:
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def provider_error_from_exception(
    error: Exception,
    *,
    model: str,
    provider: str,
    location: str,
    credentials: Iterable[str | None] = (),
) -> ProviderError:
    """Map one LiteLLM boundary exception onto the Provider error taxonomy.

    ``credentials`` are what the request was configured with; they are masked
    in the upstream error text the failure states.
    """
    error_name = type(error).__name__
    normalized_name = error_name.casefold()
    unanswered: httpx.ConnectError | None = None
    if _is_instant_inference_quota_error(error):
        category = ProviderErrorCategory.CAPACITY
        code = ProviderErrorCode.UNAVAILABLE
    elif isinstance(error, LiteLLMInvalidResponse):
        category = ProviderErrorCategory.RESPONSE
        code = ProviderErrorCode.INVALID_RESPONSE
    elif isinstance(error, TimeoutError) or "timeout" in normalized_name:
        category = ProviderErrorCategory.TRANSPORT
        code = ProviderErrorCode.TIMEOUT
    elif (unanswered := _connection_never_opened(error)) is not None:
        category = ProviderErrorCategory.TRANSPORT
        code = ProviderErrorCode.TRANSPORT_FAILED
    elif "authentication" in normalized_name or "permission" in normalized_name:
        category = ProviderErrorCategory.AUTHENTICATION
        code = ProviderErrorCode.AUTHENTICATION_FAILED
    elif "ratelimit" in normalized_name or "rate_limit" in normalized_name:
        category = ProviderErrorCategory.CAPACITY
        code = ProviderErrorCode.RATE_LIMITED
    elif "contextwindowexceeded" in normalized_name or _is_context_overflow_error(
        error
    ):
        category = ProviderErrorCategory.RESPONSE
        code = ProviderErrorCode.CONTEXT_OVERFLOW
    elif (
        "badrequest" in normalized_name
        or "notfound" in normalized_name
        or "unprocessable" in normalized_name
        or "contentpolicyviolation" in normalized_name
        or _is_client_error_rejection(error)
    ):
        category = ProviderErrorCategory.CONFIGURATION
        code = ProviderErrorCode.INVALID_CONFIGURATION
    elif _answered_server_error(error):
        category = ProviderErrorCategory.CAPACITY
        code = ProviderErrorCode.UNAVAILABLE
    else:
        category = ProviderErrorCategory.TRANSPORT
        code = ProviderErrorCode.TRANSPORT_FAILED

    context: dict[str, JsonValue] = {
        "model": model,
        "provider": provider,
        "error_type": error_name,
    }
    context.update(getattr(error, "context", {}))
    if code in (
        ProviderErrorCode.TIMEOUT,
        ProviderErrorCode.RATE_LIMITED,
        ProviderErrorCode.TRANSPORT_FAILED,
        ProviderErrorCode.UNAVAILABLE,
    ):
        retry_delay = _retry_after_hint(error)
        if retry_delay is not None:
            context["retry_after_seconds"] = retry_delay
    status_code = getattr(error, "status_code", None)
    if code is ProviderErrorCode.TRANSPORT_FAILED and unanswered is not None:
        # The SDK labels a connection that never opened with a synthetic 500;
        # no upstream answered, so the failure states the connection's own
        # error instead of an HTTP status.
        root = _root_cause(unanswered)
        context["cause_type"] = type(root).__name__
        context["details"] = str(root) or type(root).__name__
    elif isinstance(status_code, int) and not isinstance(status_code, bool):
        # Only an answer the upstream sent is its own words; a timeout or a
        # transport failure has none.
        body = getattr(error, "body", None)
        context[UPSTREAM_ERROR_KEY] = upstream_error_text(
            body=error_body(body) if isinstance(body, Mapping) else None,
            text=str(error),
            error_type=error_name,
            credentials=credentials,
            status=status_code,
        ).as_details()
    return ProviderError(
        category=category,
        code=code,
        summary=str(error) or error_name,
        location=location,
        context=context,
    )


def _retry_after_hint(error: Exception) -> float | None:
    """Project only the retry metadata exposed by the SDK or its HTTP response."""
    for headers in (
        getattr(error, "headers", None),
        getattr(getattr(error, "response", None), "headers", None),
    ):
        if not isinstance(headers, Mapping):
            continue
        for name, value in headers.items():
            if isinstance(name, str) and name.casefold() == "retry-after":
                delay = retry_after_seconds(value if isinstance(value, str) else None)
                if delay is not None:
                    return delay
    return None


def _connection_never_opened(error: BaseException) -> httpx.ConnectError | None:
    """The connect failure behind ``error``, when no connection was opened.

    A refused port, an unresolvable host or an unreachable network fails
    before any HTTP exchange. The SDK wraps that failure in its own error
    types, some of which carry a status code, so the cause chain is what
    tells it apart from an answer the upstream sent.
    """

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, httpx.ConnectError):
            return current
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return None


def _root_cause(error: BaseException) -> BaseException:
    """The innermost error ``error`` was raised from, which names the socket's own failure."""

    seen = {id(error)}
    current = error
    while (following := current.__cause__ or current.__context__) is not None:
        if id(following) in seen:
            break
        seen.add(id(following))
        current = following
    return current


def _is_client_error_rejection(error: Exception) -> bool:
    """Recognize a 4xx the upstream sent for the request itself.

    LiteLLM reports an in-stream error event as a bare ``APIError`` or wraps it
    in ``MidStreamFallbackError``, which copies the original status onto its own
    ``status_code``; neither class name says the request was refused. 408 and
    429 are the two 4xx statuses that describe the moment rather than the
    request, so they keep their retryable classification.
    """
    status_code = getattr(error, "status_code", None)
    if not isinstance(status_code, int) or isinstance(status_code, bool):
        return False
    return 400 <= status_code < 500 and status_code not in (
        _REQUEST_TIMEOUT_STATUS,
        _RATE_LIMIT_STATUS,
    )


def _answered_server_error(error: BaseException | None) -> bool:
    """Whether the upstream itself answered with a server error (HTTP 5xx).

    The provider was reached and said it cannot serve now, so it is
    unavailable, not unreachable. LiteLLM also gives a status to failures no
    upstream answered: a broken connection is its own 500 and a mid-stream
    failure with no original error a default 503. The transport failure in
    the cause chain, the connection error type and the missing original tell
    those apart.
    """

    if error is None:
        return False
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        if isinstance(current, httpx.TransportError):
            return False
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    if hasattr(error, "original_exception"):
        original = getattr(error, "original_exception", None)
        return isinstance(original, BaseException) and _answered_server_error(original)
    if "connection" in type(error).__name__.casefold():
        return False
    status_code = getattr(error, "status_code", None)
    return (
        isinstance(status_code, int)
        and not isinstance(status_code, bool)
        and status_code >= _SERVER_ERROR_STATUS
    )


def _is_instant_inference_quota_error(error: Exception) -> bool:
    """Recognize a transient gateway quota response without broadening 4xx retry.

    The gateway reports this capacity condition as a BadRequestError, which
    would otherwise be classified as permanent invalid configuration. Keep the
    match deliberately narrow so ordinary malformed requests remain terminal.
    """
    return _INSTANT_INFERENCE_QUOTA_MARKER in str(error).casefold()


def _is_context_overflow_error(error: Exception) -> bool:
    """Recognize a context rejection nested in a gateway error envelope.

    LiteLLM commonly exposes the gateway's JSON body only through an
    exception string or a provider-specific ``body``/``response`` attribute.
    Inspect a bounded projection of both so the classifier sees the upstream
    ``code=context_length_exceeded`` even when the outer exception is merely a
    generic ``BadRequestError``.
    """

    values = [str(error), bounded_json_snapshot(error)]
    for attribute in ("body", "response", "provider_error", "message", "code"):
        value = getattr(error, attribute, None)
        if value is not None:
            values.append(bounded_json_snapshot(value))
    haystack = "\n".join(values).casefold()
    return any(marker in haystack for marker in _CONTEXT_OVERFLOW_MARKERS)


__all__ = [
    "LiteLLMInvalidResponse",
    "LiteLLMResponseShapeError",
    "bounded_json_snapshot",
    "provider_error_from_exception",
    "require_first_choice",
]
