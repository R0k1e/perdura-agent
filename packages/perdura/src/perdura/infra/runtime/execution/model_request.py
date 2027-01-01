"""The provider request shape and failure record of a native Inference."""

from __future__ import annotations

from perdura.abi.execution.developer_diagnostic import DeveloperDiagnostic
from perdura.abi.execution.syscall import (
    SyscallError,
    SyscallErrorCategory,
    SyscallErrorCode,
)
from perdura.abi.json import JsonObject
from perdura.abi.plugin.media_delivery import MEDIA_HISTORY_KEY
from perdura.abi.plugin.provider import (
    PROMPT_SESSION_ID_KEY,
    LLMMessage,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
    derive_prompt_session_id,
)
from perdura.abi.plugin.upstream_error import UPSTREAM_ERROR_KEY, UpstreamErrorText
from perdura.kernel.execution.agent_prompt import (
    AgentPromptSnapshot,
    AgentProviderMessage,
)
from perdura.kernel.execution.agent_prompt_cache import agent_prompt_cache_prefix
from perdura.kernel.execution.agent_provider_message import replayed_call_text
from perdura.kernel.execution.media_history import media_history
from perdura.kernel.execution.models import ModelRequestFailure
from perdura.kernel.execution.step_sentences import (
    provider_failure_class_sentence,
    provider_failure_statement,
)
from perdura.kernel.run.failure import InferenceRequestFailed
from perdura.primitive.identities import ContextId


def _llm_message_content(
    content: str | tuple[JsonObject, ...],
) -> str | list[dict[str, object]]:
    """Cross an Agent Provider message's content into the `LLMMessage` shape.

    `LLMMessage.content` is declared `str | list[dict[str, object]]`; a
    media-bearing `AgentProviderMessage.content` is a `tuple[JsonObject, ...]`,
    so this flattens the container to `list` and normalizes each block to the
    declared key/value types, without touching a single block's shape. Every
    provider adapter's own block-by-block assembly is unchanged by this
    crossing.
    """

    if isinstance(content, str):
        return content
    return [{str(key): value for key, value in block.items()} for block in content]


def to_llm_message(message: AgentProviderMessage) -> LLMMessage:
    """Cross one rendered `AgentProviderMessage` into the `LLMMessage` ABI shape.

    `reasoning_continuity` is threaded through unchanged when the message
    carries one; `LLMMessage` is `total=False`, so a message with none simply
    omits the key rather than carrying an explicit `None`. A replayed call
    crosses in the OpenAI-chat shape every adapter reads, and a call result
    crosses with the id of the call it answers.
    """

    llm_message = LLMMessage(
        role=message.role.value,
        content=_llm_message_content(message.content),
    )
    if message.reasoning_continuity is not None:
        llm_message["reasoning_continuity"] = message.reasoning_continuity
    if message.tool_calls:
        llm_message["tool_calls"] = [
            {
                "id": call.call_id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": replayed_call_text(call),
                },
            }
            for call in message.tool_calls
        ]
    if message.tool_call_id is not None:
        llm_message["tool_call_id"] = message.tool_call_id
    return llm_message


def snapshot_request_kwargs(
    snapshot: AgentPromptSnapshot,
    *,
    context_id: ContextId,
    model_id: str,
    tool_options: dict[str, object],
) -> dict[str, object]:
    request_kwargs = dict(tool_options)
    if (prefix := agent_prompt_cache_prefix(snapshot)) is not None:
        request_kwargs["prompt_cache_directive"] = prefix.directive
    request_kwargs[PROMPT_SESSION_ID_KEY] = derive_prompt_session_id(
        context_id=context_id, model_id=model_id
    )
    if (
        settled_media := media_history(snapshot.retained_turns, model=model_id)
    ) is not None:
        request_kwargs[MEDIA_HISTORY_KEY] = settled_media
    return request_kwargs


def recorded_model_request_failure(error: SyscallError) -> ModelRequestFailure | None:
    """The typed model-request failure a recorded decision failure states.

    Read from the details `_provider_error` recorded. None for a decision
    failure that no provider answered.
    """

    details = error.details
    if not isinstance(details, dict):
        return None
    code = details.get("provider_code")
    if not isinstance(code, str):
        return None
    attempts = details.get("retry_attempts")
    raw_upstream = details.get(UPSTREAM_ERROR_KEY)
    upstream = (
        UpstreamErrorText.model_validate(raw_upstream)
        if isinstance(raw_upstream, dict)
        else None
    )
    category = details.get("provider_category")
    cause_type = details.get("cause_type", details.get("error_type"))
    cause = details.get("details")
    status = details.get("status")
    elapsed_ms = details.get("elapsed_ms")
    response_shape = details.get("response_shape")
    calls = len(error.prior_attempts) + (1 if error.provider_called else 0)
    return ModelRequestFailure(
        code=ProviderErrorCode(code),
        attempts=attempts
        if details.get("retry_exhausted") and isinstance(attempts, int)
        else None,
        upstream=upstream,
        category=ProviderErrorCategory(category) if isinstance(category, str) else None,
        cause_type=cause_type if isinstance(cause_type, str) else None,
        cause=cause if isinstance(cause, str) and cause else None,
        status=status
        if isinstance(status, int) and not isinstance(status, bool)
        else None
        if upstream is None
        else upstream.status,
        elapsed_ms=float(elapsed_ms)
        if isinstance(elapsed_ms, int | float) and not isinstance(elapsed_ms, bool)
        else None,
        response_shape=response_shape if isinstance(response_shape, str) else None,
        calls=calls or None,
    )


def inference_request_failed(
    error: ProviderError, *, model_id: str
) -> InferenceRequestFailed:
    """The failure an Inference ends with when its model request failed."""

    recorded = _provider_error(error, model_id=model_id)
    return InferenceRequestFailed(
        f"Context inference failed: {error.code}",
        agent_sentence=recorded.agent_sentence,
        model_failure=recorded_model_request_failure(recorded),
    )


def _provider_error(error: ProviderError, *, model_id: str) -> SyscallError:
    diagnostic_keys = (
        "provider",
        "model",
        "event_type",
        "upstream_code",
        "upstream_message",
        "retry_exhausted",
        "retry_attempts",
        "timeout_owner",
        "timeout_reason",
        "timeout_seconds",
        "transport_phase",
        "headers_received",
        "cause_type",
        "error_type",
        "last_provider_category",
        "last_provider_code",
        "last_provider_location",
        "last_provider_provider",
        "last_provider_error_type",
        "last_provider_cause_type",
        "last_provider_transport_phase",
        "last_provider_upstream_code",
        "last_provider_timeout_reason",
        "response_shape",
        "status",
        "details",
        "elapsed_ms",
        UPSTREAM_ERROR_KEY,
    )
    details = {
        key: value
        for key in diagnostic_keys
        if (value := error.context.get(key)) is not None
    }
    details.update(
        {
            "provider_category": error.category.value,
            "provider_code": error.code.value,
            "provider_location": error.location,
            "model": details.get("model", model_id),
        }
    )
    class_sentence = provider_failure_class_sentence(error)
    sentence = provider_failure_statement(error, class_sentence)
    return SyscallError(
        category=(
            SyscallErrorCategory.TIMEOUT
            if error.code is ProviderErrorCode.TIMEOUT
            else SyscallErrorCategory.EXTERNAL
        ),
        code=SyscallErrorCode(error.code.value),
        developer=DeveloperDiagnostic(summary=class_sentence),
        agent_sentence=sentence,
        details=details,
        usage=error.usage,
        prior_attempts=error.prior_attempts,
        provider_called=error.provider_called,
    )


__all__ = [
    "inference_request_failed",
    "recorded_model_request_failure",
    "snapshot_request_kwargs",
    "to_llm_message",
]
