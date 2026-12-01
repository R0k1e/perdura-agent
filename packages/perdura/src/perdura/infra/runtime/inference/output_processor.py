"""Output side normalization for single-call inference reliability."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from perdura.abi.plugin.provider import (
    ProviderError,
    ProviderErrorCategory,
    UsageMetrics,
)
from perdura.abi.plugin.provider_finish_reason import normalize_finish_reason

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
_PROMPT_TOO_LONG_KEYWORDS = (
    re.compile(r"prompt\s+is\s+too\s+long", re.IGNORECASE),
    re.compile(r"context_length\s*(?:exceeded)?", re.IGNORECASE),
)
_PROMPT_TOO_LONG_STRINGS = (
    "prompt is too long",
    "context_length_exceeded",
    "prompt_too_long",
)


class InferenceDecisionStatus(StrEnum):
    """Single-call outcome status family."""

    ACCEPT = "accept"
    CONTINUE = "continue"
    RETRY_WITH_ADJUSTED_OUTPUT_BUDGET = "retry_with_adjusted_output_budget"
    RETRY_WITH_PROMPT_COMPACTION = "retry_with_prompt_compaction"
    FAIL = "fail"


class FailureKind(StrEnum):
    """Failure classes recognized by the single-call output processor."""

    OUTPUT_CAP_EXCEEDED = "output_cap_exceeded"
    PROMPT_TOO_LONG = "prompt_too_long"
    TRANSIENT_TRANSPORT = "transient_transport"
    PROVIDER_OUTAGE_EXHAUSTED = "provider_outage_exhausted"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class FailureSignal:
    kind: FailureKind
    message: str
    retryable: bool = False
    provider_hint: str = ""
    available_output_tokens: int | None = None


@dataclass(frozen=True)
class OutputDecision:
    status: InferenceDecisionStatus
    content: str
    usage: UsageMetrics
    finish_reason: str
    failure: FailureSignal | None = None


class OutputProcessor:
    """Normalize outputs and decide whether a call is reliable enough to accept."""

    def assess_success(
        self,
        content: str,
        usage: UsageMetrics,
        finish_reason: str,
        *,
        response_items: list[dict[str, object]] | None = None,
        debug_request_url: str = "",
    ) -> OutputDecision:
        normalized_content = str(content)
        normalized_finish = normalize_finish_reason(finish_reason)

        reasoning_items = _extract_response_items(response_items, item_type="reasoning")
        message_items = _extract_response_items(response_items, item_type="message")
        if _is_only_reasoning_with_no_text(
            reasoning_items, message_items, normalized_content
        ):
            return OutputDecision(
                status=InferenceDecisionStatus.ACCEPT,
                content="",
                usage=usage,
                finish_reason="incomplete",
            )

        if _is_commentary_or_in_progress_item(message_items, normalized_finish):
            return OutputDecision(
                status=InferenceDecisionStatus.ACCEPT,
                content=normalized_content,
                usage=usage,
                finish_reason="incomplete",
            )

        return OutputDecision(
            status=InferenceDecisionStatus.ACCEPT,
            content=normalized_content,
            usage=usage,
            finish_reason=normalized_finish,
        )

    def assess_failure(
        self,
        error: ProviderError,
        debug_request_url: str = "",
    ) -> FailureSignal:
        text = _provider_error_text(error)
        if error.context.get("retry_exhausted") is True:
            return FailureSignal(
                kind=FailureKind.PROVIDER_OUTAGE_EXHAUSTED,
                message=_failure_message(text, debug_request_url),
                retryable=True,
            )
        parsed_available = parse_available_output_tokens_from_error(text)
        if parsed_available is not None and not _is_prompt_too_long_error(text):
            return FailureSignal(
                kind=FailureKind.OUTPUT_CAP_EXCEEDED,
                message=_failure_message(
                    f"Output cap exceeded; available_output_tokens={parsed_available}",
                    debug_request_url,
                ),
                retryable=True,
                available_output_tokens=max(1, parsed_available),
            )
        if _is_prompt_too_long_error(text):
            return FailureSignal(
                kind=FailureKind.PROMPT_TOO_LONG,
                message=_failure_message(
                    "Prompt too long for model context.", debug_request_url
                ),
                retryable=False,
            )
        if error.category in (
            ProviderErrorCategory.TRANSPORT,
            ProviderErrorCategory.CAPACITY,
        ):
            return FailureSignal(
                kind=FailureKind.TRANSIENT_TRANSPORT,
                message=_failure_message(text, debug_request_url),
                retryable=True,
            )
        return FailureSignal(
            kind=FailureKind.UNKNOWN,
            message=_failure_message(text, debug_request_url),
            retryable=False,
        )


def _provider_error_text(error: ProviderError) -> str:
    context_text = " ".join(str(value) for value in error.context.values())
    if not context_text:
        return error.summary
    return f"{error.summary} {context_text}"


def parse_available_output_tokens_from_error(error_msg: str) -> int | None:
    """Extract available output token budget from provider output-cap errors."""
    if not error_msg:
        return None
    lowered = error_msg.lower()
    if _is_prompt_too_long_error(lowered):
        return None
    if not any(pattern.search(error_msg) for pattern in _OUTPUT_CAP_KEYWORD_PATTERNS):
        return None
    for pattern in _AVAILABLE_OUTPUT_TOKENS_PATTERNS:
        match = pattern.search(error_msg)
        if match:
            value = int(match.group(1))
            if value >= 1:
                return value
    return None


def _is_prompt_too_long_error(error_msg: str | None) -> bool:
    if not error_msg:
        return False
    lowered = str(error_msg).lower()
    if any(keyword in lowered for keyword in _PROMPT_TOO_LONG_STRINGS):
        return True
    return any(pattern.search(lowered) for pattern in _PROMPT_TOO_LONG_KEYWORDS)


def _failure_message(message: str, debug_request_url: str) -> str:
    if not debug_request_url:
        return message
    return f"{message} request={debug_request_url}"


def _extract_response_items(
    response_items: list[dict[str, object]] | None,
    *,
    item_type: str,
) -> list[dict[str, object]]:
    if not response_items:
        return []
    return [
        item
        for item in response_items
        if isinstance(item, dict)
        and str(item.get("type") or "").strip().lower() == item_type
    ]


def _is_only_reasoning_with_no_text(
    reasoning_items: list[dict[str, object]],
    message_items: list[dict[str, object]],
    content: str,
) -> bool:
    if content.strip():
        return False
    return bool(reasoning_items) and not message_items


def _is_commentary_or_in_progress_item(
    message_items: list[dict[str, object]],
    finish_reason: str,
) -> bool:
    if finish_reason == "incomplete":
        return True
    for message in message_items:
        phase = str(message.get("phase") or "").strip().lower()
        status = str(message.get("status") or "").strip().lower()
        if phase in {"commentary", "analysis"}:
            return True
        if status in {"in_progress", "queued", "incomplete"}:
            return True
    return False


__all__ = [
    "FailureKind",
    "FailureSignal",
    "InferenceDecisionStatus",
    "OutputDecision",
    "OutputProcessor",
    "parse_available_output_tokens_from_error",
]
