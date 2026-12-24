"""The inference rules every built-in model provider follows.

One statement of what does not depend on the endpoint: which request options
the Kernel hands over, how a reported token count is read, which error class a
failure code belongs to, what a refused request states, and how one rejected
login is read again. A provider module keeps its wire shapes and its login.
"""

from __future__ import annotations

import json
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Mapping,
    MutableMapping,
    Sequence,
)

import anyio
import httpx
from anyio.to_thread import run_sync
from perdura.abi.execution.deadline import LocalDeadline
from perdura.abi.json import JsonValue, is_string_object_dict
from perdura.abi.plugin.provider import (
    CREDENTIAL_REJECTED_STATUS_CODES,
    NATIVE_TOOL_CHOICE_POLICY_KEY,
    NativeToolChoicePolicy,
    PromptCacheDirective,
    ProviderError,
    ProviderErrorCategory,
    ProviderErrorCode,
)
from perdura.abi.plugin.upstream_error import (
    UpstreamErrorText,
    error_body,
    upstream_error_text,
)

PROVIDER_ERROR_CATEGORY: Mapping[ProviderErrorCode, ProviderErrorCategory] = {
    ProviderErrorCode.AUTHENTICATION_FAILED: ProviderErrorCategory.AUTHENTICATION,
    ProviderErrorCode.CLIENT_OUTDATED: ProviderErrorCategory.CONFIGURATION,
    ProviderErrorCode.CONTEXT_OVERFLOW: ProviderErrorCategory.RESPONSE,
    ProviderErrorCode.INVALID_CONFIGURATION: ProviderErrorCategory.CONFIGURATION,
    ProviderErrorCode.INVALID_RESPONSE: ProviderErrorCategory.RESPONSE,
    ProviderErrorCode.RATE_LIMITED: ProviderErrorCategory.CAPACITY,
    ProviderErrorCode.TIMEOUT: ProviderErrorCategory.TRANSPORT,
    ProviderErrorCode.TRANSPORT_FAILED: ProviderErrorCategory.TRANSPORT,
    ProviderErrorCode.UNAVAILABLE: ProviderErrorCategory.CAPACITY,
}


def require_bound_model(location: str, *, bound: str, requested: str) -> None:
    """Refuse a request naming another model than the service was built for."""
    if requested and requested != bound:
        raise ValueError(
            f"{location}: model_name does not match the service's bound model; "
            f"bound={bound!r} requested={requested!r}"
        )


def take_tool_choice_policy(
    request_kwargs: MutableMapping[str, object], *, provider: str
) -> NativeToolChoicePolicy | None:
    policy = request_kwargs.pop(NATIVE_TOOL_CHOICE_POLICY_KEY, None)
    if policy is not None and not isinstance(policy, NativeToolChoicePolicy):
        raise ValueError(
            f"{provider} native tool-choice policy must be a NativeToolChoicePolicy; "
            f"actual={type(policy).__name__}"
        )
    return policy


def take_prompt_cache_directive(
    request_kwargs: MutableMapping[str, object], *, provider: str
) -> PromptCacheDirective | None:
    if "prompt_cache_key" in request_kwargs:
        raise ValueError(
            f"{provider} prompt_cache_key is provider-owned and cannot be supplied "
            "by the caller; pass PromptCacheDirective instead."
        )
    directive = request_kwargs.pop("prompt_cache_directive", None)
    if directive is not None and not isinstance(directive, PromptCacheDirective):
        raise ValueError(
            f"{provider} prompt_cache_directive must be PromptCacheDirective; "
            f"actual={type(directive).__name__}"
        )
    return directive


def read_function_tool(
    raw_tool: object, *, location: str
) -> tuple[str, str, dict[str, object]]:
    """The name, description and parameters of one neutral function tool."""
    if not is_string_object_dict(raw_tool):
        raise ValueError(f"{location} must be an object")
    if raw_tool.get("type") != "function":
        raise ValueError(f"{location} must have type='function'")
    name = raw_tool.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{location} needs a name")
    parameters = raw_tool.get("parameters")
    if not is_string_object_dict(parameters):
        raise ValueError(f"{location} needs object parameters")
    return name.strip(), str(raw_tool.get("description") or ""), parameters


def responses_call_id(raw_id: object) -> str:
    """The Responses ``call_id`` of a replayed call, or an empty string.

    A ``call|item`` pair keeps its call, and an item id becomes a call id.
    """
    value = raw_id.strip() if isinstance(raw_id, str) else ""
    if "|" in value:
        value = value.split("|", 1)[0].strip()
    if value.startswith("fc_") and len(value) > 3:
        return f"call_{value[3:]}"
    return value


def responses_function_call(
    call_id: str, name: str, arguments: object
) -> dict[str, object]:
    """One replayed call as a Responses ``function_call`` input item."""
    if isinstance(arguments, Mapping):
        text = json.dumps(arguments, ensure_ascii=False)
    else:
        text = arguments if isinstance(arguments, str) else str(arguments or "{}")
    return {
        "type": "function_call",
        "call_id": call_id,
        "name": name.strip(),
        "arguments": text.strip() or "{}",
    }


def stop_sequence_list(value: object, *, provider: str) -> list[str]:
    """The configured stop sequences; an empty one names no place to stop."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list | tuple):
        texts = [item for item in value if isinstance(item, str)]
        if len(texts) == len(value):
            return [text for text in texts if text]
    raise ValueError(f"Invalid {provider} stop value: expected string or list[str]")


def truncate_at_first_stop(
    content: str, stop_sequences: Sequence[str]
) -> tuple[str, bool]:
    """The content before the earliest stop sequence, and whether one matched."""
    found = [index for stop in stop_sequences if (index := content.find(stop)) >= 0]
    return (content[: min(found)], True) if found else (content, False)


def read_stream_event(line: str) -> dict[str, object] | None:
    """The JSON object one server-sent line carries, or None for any other line.

    A data line that is not valid JSON lost part of the reply, so it ends the
    attempt as a transport failure. Skipping it would leave a silently wrong
    answer.
    """
    if not line.startswith("data:"):
        return None
    data = line.removeprefix("data:").strip()
    if not data or data == "[DONE]":
        return None
    try:
        event = json.loads(data)
    except json.JSONDecodeError as exc:
        raise httpx.RemoteProtocolError(
            f"The model stream carried an event that is not valid JSON: {exc}"
        ) from exc
    return event if is_string_object_dict(event) else None


def reported_count(usage: object, key: str) -> int | None:
    """A count the provider actually reported, or None when it did not.

    A missing, non-numeric or boolean field stays None rather than reading as
    zero: a token count is never fabricated (USAGE-AUTH-002).
    """
    value = usage.get(key) if isinstance(usage, Mapping) else None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def largest_reported(*values: int | None) -> int | None:
    """The larger of two exclusive spellings of one count, or None for neither."""
    present = tuple(value for value in values if value is not None)
    return max(present) if present else None


def sum_reported(*values: int | None) -> int | None:
    """The sum of the reported parts, or None when none was (USAGE-AUTH-005)."""
    present = tuple(value for value in values if value is not None)
    return sum(present) if present else None


def require_cache_within_input(
    *,
    provider: str,
    model: str,
    input_tokens: int | None,
    cached: int | None,
    writes: int | None,
    output_tokens: int | None,
) -> None:
    """Refuse a count that reports more cached or written input than input.

    Both are a breakdown of the input, never an addition to it. Clamping here
    would hide a provider whose accounting disagrees.
    """
    if input_tokens is None:
        return
    counts = f"model={model!r} input={input_tokens} cached={cached} "
    if cached is not None and cached > input_tokens:
        raise ValueError(
            f"{provider} usage reports more cached input than input; "
            f"{counts}output={output_tokens}"
        )
    if writes is not None and writes > input_tokens - (cached or 0):
        raise ValueError(
            f"{provider} usage reports more cache writes than uncached input; "
            f"{counts}writes={writes} output={output_tokens}"
        )


def provider_error(
    code: ProviderErrorCode,
    summary: str,
    *,
    provider: str,
    model: str,
    location: str,
    context: Mapping[str, JsonValue] | None = None,
    provider_called: bool = True,
) -> ProviderError:
    """One provider failure, with the category its code belongs to."""
    return ProviderError(
        category=PROVIDER_ERROR_CATEGORY[code],
        code=code,
        summary=summary,
        location=location,
        context={"provider": provider, "model": model, **(context or {})},
        provider_called=provider_called,
    )


def refused_status_code(status: int) -> ProviderErrorCode:
    """What an HTTP refusal says when its body states nothing more specific."""
    if status in CREDENTIAL_REJECTED_STATUS_CODES:
        return ProviderErrorCode.AUTHENTICATION_FAILED
    if status == 429:
        return ProviderErrorCode.RATE_LIMITED
    if status == 408 or status >= 500:
        return ProviderErrorCode.UNAVAILABLE
    return ProviderErrorCode.INVALID_CONFIGURATION


def refused_request_text(
    response_text: str,
    *,
    error_type: str,
    credentials: tuple[str, ...],
    status: int | None,
) -> UpstreamErrorText:
    """A refused request's own answer, with the request's credentials masked."""
    try:
        body = error_body(json.loads(response_text))
    except ValueError:
        body = None
    return upstream_error_text(
        body=body,
        text=response_text,
        error_type=error_type,
        credentials=credentials,
        status=status,
    )


def cause_type(exc: BaseException) -> str:
    return f"{type(exc).__module__}.{type(exc).__name__}"


def stream_timeout_context(
    exc: BaseException, **details: JsonValue
) -> dict[str, JsonValue]:
    """What a response-stream timeout states about its owner.

    An idle timeout the shared liveness guard raised carries its own context,
    which wins. A plain timeout comes from the operation deadline.
    """
    return {
        "timeout_reason": "response_stream",
        "timeout_owner": "operation_deadline",
        "cause_type": cause_type(exc),
        **details,
        **getattr(exc, "context", {}),
    }


async def reread_login[Login](
    read: Callable[[], Login | None], deadline: LocalDeadline
) -> Login | None:
    """Read a rejected login again within what remains of the operation."""
    with anyio.move_on_after(deadline.transport_timeout_seconds(anyio.current_time())):
        return await run_sync(read, abandon_on_cancel=True)
    return None


async def close_stream(stream: AsyncIterator[object]) -> None:
    """Release a stream's connection now, even when the reader is cancelled.

    Leaving the reading loop early suspends the generator at its yield with the
    HTTP client still open.
    """
    if isinstance(stream, AsyncGenerator):
        with anyio.CancelScope(shield=True):
            await stream.aclose()
