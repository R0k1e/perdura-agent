"""Ownership of SDK stream response holders across inference and search."""

from __future__ import annotations

from collections.abc import AsyncIterable, AsyncIterator
from contextlib import AbstractContextManager, asynccontextmanager, nullcontext

import anyio
from loguru import logger
from perdura.abi.execution.deadline import LocalDeadline
from perdura.plugins.builtin.litellm.sdk import (
    LlmProviders,
    get_async_httpx_client,
    litellm,
)

# LiteLLM puts ``timeout`` in its OpenAI client cache key, so a varying
# per-call float creates a new client and TCP connection every time. Fixed
# ceilings keep the cache key constant while ``deadline_scope`` enforces the
# caller's exact deadline.
_TRANSPORT_TIMEOUT_CLASSES: tuple[float, ...] = (60.0, 600.0, 3600.0, 86400.0)


def fixed_transport_timeout(remaining: float | None) -> float | None:
    """Bucket a finite deadline into a fixed LiteLLM timeout class."""
    if remaining is None:
        return None
    for ceiling in _TRANSPORT_TIMEOUT_CLASSES:
        if remaining <= ceiling:
            return ceiling
    return _TRANSPORT_TIMEOUT_CLASSES[-1]


def deadline_scope(deadline: LocalDeadline | None) -> AbstractContextManager[object]:
    """Bound an upstream attempt by ``deadline`` when it carries a finite limit."""
    if deadline is None or deadline.is_idle_only:
        return nullcontext()
    return anyio.fail_after(deadline.remaining_seconds(anyio.current_time()))


def anthropic_stream_client() -> object:
    """Loop-scoped LiteLLM HTTP client for Anthropic streams.

    LiteLLM's Anthropic stream path falls back to process-global
    ``module_level_aclient`` when ``client`` is omitted, so concurrent event
    loops close each other's session mid-stream.
    """
    return get_async_httpx_client(llm_provider=LlmProviders.ANTHROPIC)


# litellm raises this at the end of an OpenAI chat stream that carried chunks
# but no finish_reason: a gateway that ends with `[DONE]` or a plain close
# without one. litellm 1.100.4 closed such a stream with a synthetic "stop".
# The error type does not separate it from other mid-stream failures, so the
# message of the wrapped error is the one signal that does.
_STREAM_ENDED_WITHOUT_FINISH_REASON = "Stream ended before a finish_reason"


def _is_stream_end_without_finish_reason(error: Exception) -> bool:
    if not isinstance(error, litellm.exceptions.MidStreamFallbackError):
        return False
    original = error.original_exception
    return (
        not error.is_pre_first_chunk
        and isinstance(original, litellm.APIConnectionError)
        and _STREAM_ENDED_WITHOUT_FINISH_REASON in str(original)
    )


async def end_stream_without_finish_reason(
    stream: AsyncIterable[object],
) -> AsyncIterator[object]:
    """Iterate a litellm stream; a stream that delivered chunks and then ended
    without a finish_reason is a completed stream.

    An error before the first chunk, a transport failure and an HTTP error
    keep their own classification.
    """
    try:
        async for event in stream:
            yield event
    except litellm.exceptions.MidStreamFallbackError as error:
        if not _is_stream_end_without_finish_reason(error):
            raise


@asynccontextmanager
async def own_stream(stream: object) -> AsyncIterator[None]:
    try:
        yield
    finally:
        # Responses iterators and wrapped Anthropic iterators expose different
        # holders. One owner closes every distinct holder, even on cancellation.
        holders = (
            getattr(
                getattr(stream, "completion_stream", None), "streaming_response", None
            ),
            getattr(stream, "response", None),
            stream,
        )
        closed: set[int] = set()
        for holder in holders:
            if holder is None or id(holder) in closed:
                continue
            closed.add(id(holder))
            close = getattr(holder, "aclose", None)
            if callable(close):
                with anyio.move_on_after(1.0, shield=True):
                    try:
                        await close()
                    except Exception:
                        logger.warning("[LLM] upstream stream cleanup failed")
